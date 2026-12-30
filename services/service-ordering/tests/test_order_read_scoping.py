"""Dedicated service-ordering read-scoping suite (task 4.4, design › Test
design hooks › ``services/service-ordering/tests/``).

Everything is driven through the real router with an **evaluating policy
stand-in** that mirrors the five Cedar order-read permits (design D2): a
collection gate on ``ServiceOrderCollection`` and a record decision on
``ServiceOrder`` / ``ServiceOrderDecomposition`` carrying the product order's
effective customer keys as ``targetCustomers``. The in-memory DSQL fake holds
the ``product_order_customer`` projection (read-only for this component) and
the identity directory rows.

Coverage (spec scenarios in ``specs/service-ordering/spec.md`` and TM-01..TM-04
in ``factory/threat-model.md``):

- the full role matrix (``galaxy-pm``, ``pm-b``, ``pgm-1`` union, ``pm-ops``
  mixed unrestricted, ``pm-empty``, ``admin-1``, ``ops-1``, ``ro-1``,
  ``cat-1``, machine Client) across list/get/cancellation/decomposition;
- list/get/cancellation/decomposition flows, scope from
  ``product_order_customer`` with the service-order snapshot ignored;
- the ``productOrderId`` oracle (unknown and out-of-scope identical 403 body
  and status, no count; in-scope page; unrestricted unknown empty 200);
- empty-scope short-circuit, unassignment and role-change timing;
- VP call counts (1 collection, 2 single/sub-resource, 0 malformed path id);
- the DSQL round-trip budget from design › Data model §3 (no per-row customer
  lookup on collections; count and page share the same scope predicate);
- 503 injection per handler group (gate before load; item-only ``on_call=2``
  with no data and no order data in logs);
- the TM-02 failure matrix (filter-refusal audit insert failure → contained
  500 with the refusal standing; handler-side scope lookup failure → 503
  ``PolicyServiceUnavailable`` with no audit row; order-store DSQL failure →
  503 ``ServiceUnavailable``; directory failure inside ``authorize()`` → 503
  ``PolicyServiceUnavailable`` plus a ``request.unavailable`` audit row);
- refusal integrity, refusal logs (action/target/principal only, never order
  data) and audit rows.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from galaxy_common.auth import Caller
from galaxy_common.observability import CorrelationFilter
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event

from service_ordering import deps, router

BASE = "/tmf-api/serviceOrderingManagement/v5"
COLLECTION = f"{BASE}/serviceOrder"

#: The product-order ids of the scoped layout (30 customer-a, 20 customer-b,
#: 10 cust-1, 40 no-customer service orders — the spec's 100-order volume).
PO_A = "a1b2c3d4-0000-4000-8000-0000000000a1"
PO_B = "b1b2c3d4-0000-4000-8000-0000000000b2"
PO_C1 = "c1b2c3d4-0000-4000-8000-0000000000c1"
PO_N = "d1b2c3d4-0000-4000-8000-0000000000d4"
UNKNOWN_PO_ID = "7f0c0f0e-0000-4000-8000-000000000000"
UNKNOWN_ID = "7f0c0f0e-0000-4000-8000-000000000000"

CUSTOMER_A = "customer-a"
CUSTOMER_B = "customer-b"
CUSTOMER_C1 = "cust-1"

#: The TMF ``Error`` body keys only (refusal-integrity assertion).
_TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)

#: The role sets of the permits (design D2).
_SCOPED_ROLES = frozenset({"customerProjectManager", "programManager"})
_UNRESTRICTED_ROLES = frozenset(
    {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
)

#: The verified principals of the spec/design fixture set.
GALAXY_PM = Caller(kind="user", subject="galaxy-pm", roles=("customerProjectManager",))
PM_B = Caller(kind="user", subject="pm-b", roles=("customerProjectManager",))
PGM_1 = Caller(kind="user", subject="pgm-1", roles=("programManager",))
PM_OPS = Caller(
    kind="user",
    subject="pm-ops",
    roles=("customerProjectManager", "orderOperations"),
)
PM_EMPTY = Caller(kind="user", subject="pm-empty", roles=("customerProjectManager",))
ADMIN_1 = Caller(kind="user", subject="admin-1", roles=("admin",))
OPS_1 = Caller(kind="user", subject="ops-1", roles=("orderOperations",))
RO_1 = Caller(kind="user", subject="ro-1", roles=("internalReadOnly",))
CAT_1 = Caller(kind="user", subject="cat-1", roles=("catalogManager",))
CLIENT = Caller(kind="client", subject="client-service-ordering-m2m", roles=())

#: Standard LogRecord attributes — used to isolate the structured extras a
#: refusal log record carries (action/target/principal and nothing else).
_STANDARD_RECORD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__)


# --------------------------------------------------------------------------
# Evaluating policy stand-in (mirrors the five Cedar order-read permits)
# --------------------------------------------------------------------------


class _OrderReadPolicyClient:
    """Evaluates the order-read permits for the service-ordering reads.

    Mirrors design D2/D4: Client → allow; unrestricted users (any of
    ``admin``/``orderOperations``/``integrationEngineer``/``internalReadOnly``
    or no scoped role) → allow; a customer-scoped user (``customerProjectManager``
    or ``programManager`` and none of the four unrestricted roles) → allowed on
    ``ServiceOrderCollection`` (the gate ignores ``targetCustomers``), and on
    ``ServiceOrder`` / ``ServiceOrderDecomposition`` only when the context
    carries a non-empty ``targetCustomers`` set intersecting
    ``assignedCustomers``. An empty target set denies a scoped caller.

    Supports scripted fault injection: ``deny_gate`` denies the collection
    gate, ``fail_on_call`` raises on the 1-based call index (item-only outage
    at 2), and ``raises`` fails every call (gate outage).
    """

    def __init__(
        self,
        *,
        deny_gate: bool = False,
        fail_on_call: int | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.deny_gate = deny_gate
        self.fail_on_call = fail_on_call
        self.raises = raises

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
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
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise RuntimeError("VP timeout")
        if action.get("actionId") != "readServiceOrderData":
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        resource_type = resource.get("entityType")
        if principal.get("entityType") == "Client":
            return IsAuthorizedResult(decision="ALLOW")
        roles = self._roles(entities)
        scoped = bool(roles & _SCOPED_ROLES) and not (roles & _UNRESTRICTED_ROLES)
        if not scoped:
            return IsAuthorizedResult(decision="ALLOW")
        if resource_type == "ServiceOrderCollection":
            if self.deny_gate:
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            return IsAuthorizedResult(decision="ALLOW")
        if resource_type in ("ServiceOrder", "ServiceOrderDecomposition"):
            assigned = {
                item["string"]
                for item in (context.get("assignedCustomers") or {}).get("set") or []
            }
            targets = {
                item["string"]
                for item in (context.get("targetCustomers") or {}).get("set") or []
                if isinstance(item, dict)
            }
            if targets and assigned & targets:
                return IsAuthorizedResult(decision="ALLOW")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


def _install_policy(
    *,
    deny_gate: bool = False,
    fail_on_call: int | None = None,
    raises: Exception | None = None,
) -> _OrderReadPolicyClient:
    policy = _OrderReadPolicyClient(
        deny_gate=deny_gate, fail_on_call=fail_on_call, raises=raises
    )
    deps.set_vp_client(policy)
    return policy


# --------------------------------------------------------------------------
# Request, response and assertion helpers
# --------------------------------------------------------------------------


def _request(
    method: str,
    path: str,
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    return router.handler(
        make_api_event(method=method, path=path, query_string=query, headers=headers),
        None,
    )


def _list(query: str = "", *, headers: dict[str, str] | None = None) -> dict[str, Any]:
    return _request("GET", COLLECTION, query=query, headers=headers)


def _get(order_id: str, *, headers: dict[str, str] | None = None) -> dict[str, Any]:
    return _request("GET", f"{COLLECTION}/{order_id}", headers=headers)


def _get_cancellation(
    cancellation_id: str, *, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return _request(
        "GET", f"{BASE}/cancelServiceOrder/{cancellation_id}", headers=headers
    )


def _get_run(
    product_order_id: str, *, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return _request("GET", f"{BASE}/decomposition/{product_order_id}", headers=headers)


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _head(result: dict[str, Any]) -> dict[str, Any]:
    return {str(key).lower(): value for key, value in result["headers"].items()}


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("identity_audit_entry", []))


def _assert_error(
    result: dict[str, Any],
    status: int,
    *,
    reason: str | None = None,
    status_field: bool = True,
) -> dict[str, Any]:
    """A refusal is a TMF ``Error`` body only, with count headers absent."""
    assert result["statusCode"] == status
    body = _body(result)
    assert isinstance(body, dict)
    assert set(body) <= _TMF_ERROR_KEYS
    assert body.get("code") == str(status)
    assert body.get("reason")
    if reason is not None:
        assert body["reason"] == reason
    if status_field:
        assert body.get("status") == str(status)
    headers = _head(result)
    assert "x-total-count" not in headers
    assert "x-result-count" not in headers
    assert headers.get("x-correlation-id")
    return body


def _assert_audit_row(
    row: dict[str, Any],
    *,
    action: str,
    outcome: str,
    target: str,
    actor: str,
    actor_kind: str = "user",
) -> None:
    assert row["action"] == action
    assert row["outcome"] == outcome
    assert row["target"] == target
    assert row["actor"] == actor
    assert row["actor_kind"] == actor_kind
    assert isinstance(row["correlation_id"], str) and row["correlation_id"]


def _custom_log_attrs(record: logging.LogRecord) -> dict[str, Any]:
    """The structured extras a log record carries beyond the LogRecord fields."""
    # ``message`` is set by the Formatter after getMessage() — a standard
    # LogRecord attribute, not a structured extra.
    excluded = _STANDARD_RECORD_ATTRS | {"message"}
    return {key: value for key, value in record.__dict__.items() if key not in excluded}


def _record_text(record: logging.LogRecord) -> str:
    pieces = [record.getMessage()]
    for key, value in _custom_log_attrs(record).items():
        pieces.append(f"{key}={value}")
    if record.exc_text:
        pieces.append(record.exc_text)
    return " ".join(pieces)


def _secrets() -> tuple[str, ...]:
    """Strings that must never appear in a refusal body or a refusal log."""
    return (
        CUSTOMER_A,
        CUSTOMER_B,
        CUSTOMER_C1,
        "secret-order-description",
        "enterprise-secret",
        "secret-external-id",
        "secret-item-id",
        "relatedParty",
        "relatedEntity",
        "serviceOrderItem",
    )


# --------------------------------------------------------------------------
# Data seeding
# --------------------------------------------------------------------------


def _seed_scoped_layout(dsql: Any) -> dict[str, str]:
    """Seed the spec's 100 service orders, the projection and the directory.

    30 service orders for ``PO_A`` (customer-a), 20 for ``PO_B`` (customer-b),
    10 for ``PO_C1`` (cust-1), 40 for ``PO_N`` (no customer). States: 4
    customer-a, 6 customer-b and 8 no-customer orders ``inProgress``
    (spec scenario "The state filter counts only visible orders").
    Assignments: galaxy-pm→customer-a, pm-b→customer-b, pm-1→customer-a,
    pm-2→customer-b, pm-ops→customer-a; pgm-1 supervises pm-1 and pm-2.
    Returns the first order id of each group.
    """
    base = datetime(2026, 12, 1, tzinfo=UTC)
    rows: list[dict[str, Any]] = []
    ids: dict[str, str] = {}
    groups = [
        (0, 30, PO_A, 4, "so_a"),
        (30, 50, PO_B, 6, "so_b"),
        (50, 60, PO_C1, 0, "so_c1"),
        (60, 100, PO_N, 8, "so_n"),
    ]
    for start, end, product_order_id, in_progress, name in groups:
        for index in range(start, end):
            order_id = str(uuid.UUID(int=index + 1))
            if index == start:
                ids[name] = order_id
            timestamp = (base + timedelta(minutes=index)).isoformat()
            rows.append(
                {
                    "id": order_id,
                    "product_order_id": product_order_id,
                    "state": "inProgress"
                    if index - start < in_progress
                    else "acknowledged",
                    "category": None,
                    "description": None,
                    "priority": None,
                    "requested_start_date": None,
                    "requested_completion_date": None,
                    "order_payload": {"relatedParty": []},
                    "created_at": timestamp,
                    "updated_at": timestamp,
                }
            )
    dsql.seed("service_order", rows)
    dsql.seed(
        "product_order_customer",
        [
            {
                "product_order_id": PO_A,
                "customer_key": CUSTOMER_A,
                "inherited": False,
            },
            {
                "product_order_id": PO_B,
                "customer_key": CUSTOMER_B,
                "inherited": False,
            },
            {
                "product_order_id": PO_C1,
                "customer_key": CUSTOMER_C1,
                "inherited": False,
            },
        ],
    )
    dsql.seed(
        "identity_customer_assignment",
        [
            {"user_id": "galaxy-pm", "customer_key": CUSTOMER_A},
            {"user_id": "pm-b", "customer_key": CUSTOMER_B},
            {"user_id": "pm-1", "customer_key": CUSTOMER_A},
            {"user_id": "pm-2", "customer_key": CUSTOMER_B},
            {"user_id": "pm-ops", "customer_key": CUSTOMER_A},
        ],
    )
    dsql.seed(
        "identity_program_assignment",
        [
            {"program_manager_user_id": "pgm-1", "project_manager_user_id": "pm-1"},
            {"program_manager_user_id": "pgm-1", "project_manager_user_id": "pm-2"},
        ],
    )
    return ids


def _seed_item(dsql: Any, order_id: str, *, item_id: str | None = None) -> str:
    item_id = item_id or str(uuid.uuid4())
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
                "past_ponr": False,
                "ponr_details": None,
                "characteristics": {"bandwidthMbps": 500},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    return item_id


def _seed_cancellation(
    dsql: Any, service_order_id: str, *, reason: str = "withdrawn"
) -> str:
    cancellation_id = str(uuid.uuid4())
    dsql.seed(
        "service_order_cancellation",
        [
            {
                "id": cancellation_id,
                "service_order_id": service_order_id,
                "state": "accepted",
                "cancellation_reason": reason,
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


def _seed_run(
    dsql: Any,
    product_order_id: str,
    *,
    kind: str = "create",
    status: str = "succeeded",
    service_order_id: str | None = None,
    failure_report: dict[str, Any] | None = None,
) -> str:
    run_id = str(uuid.uuid4())
    dsql.seed(
        "decomposition_run",
        [
            {
                "id": run_id,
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
    return run_id


# --------------------------------------------------------------------------
# Role matrix
# --------------------------------------------------------------------------


_ROLE_MATRIX = [
    pytest.param(GALAXY_PM, 30, {PO_A}, id="galaxy-pm"),
    pytest.param(PM_B, 20, {PO_B}, id="pm-b"),
    pytest.param(PGM_1, 50, {PO_A, PO_B}, id="pgm-1-union"),
    pytest.param(PM_OPS, 100, {PO_A, PO_B, PO_C1, PO_N}, id="pm-ops-mixed"),
    pytest.param(PM_EMPTY, 0, set(), id="pm-empty"),
    pytest.param(ADMIN_1, 100, {PO_A, PO_B, PO_C1, PO_N}, id="admin-1"),
    pytest.param(OPS_1, 100, {PO_A, PO_B, PO_C1, PO_N}, id="ops-1"),
    pytest.param(RO_1, 100, {PO_A, PO_B, PO_C1, PO_N}, id="ro-1"),
    pytest.param(CAT_1, 100, {PO_A, PO_B, PO_C1, PO_N}, id="cat-1"),
    pytest.param(CLIENT, 100, {PO_A, PO_B, PO_C1, PO_N}, id="machine-client"),
]


@pytest.mark.parametrize(("caller", "expected_total", "expected_orders"), _ROLE_MATRIX)
def test_role_matrix_collection_totals(
    as_caller: Any,
    dsql: Any,
    caller: Caller,
    expected_total: int,
    expected_orders: set[str],
) -> None:
    """The spec role matrix: scoped callers count only their assigned
    customers' service orders; unrestricted callers (and the machine Client)
    count all 100 including orders of product orders with no customer."""
    layout = _seed_scoped_layout(dsql)
    as_caller(caller)
    policy = _install_policy()
    result = _list("limit=100")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == str(expected_total)
    assert result["headers"]["x-result-count"] == str(expected_total)
    items = _body(result)
    assert len(items) == expected_total
    assert {item["relatedEntity"][0]["id"] for item in items} == expected_orders
    if expected_total == 0:
        # The empty-scope short-circuit issues no count/page or projection SQL.
        assert dsql.sql_for("FROM service_order") == []
        assert dsql.sql_for("FROM product_order_customer") == []
    # Every collection read makes exactly one gate decision.
    assert len(policy.calls) == 1
    gate = policy.calls[0]
    assert gate["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "readServiceOrderData",
    }
    assert gate["resource"] == {
        "entityType": "ServiceOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in gate["context"]
    assert _audit_rows(dsql) == []
    returned = {item["id"] for item in items}
    if PO_A in expected_orders:
        assert layout["so_a"] in returned
    if PO_B in expected_orders:
        assert layout["so_b"] in returned
    if PO_N in expected_orders:
        assert layout["so_n"] in returned


_SINGLE_MATRIX = [
    pytest.param(GALAXY_PM, "so_a", 200, id="galaxy-pm-assigned"),
    pytest.param(GALAXY_PM, "so_b", 403, id="galaxy-pm-other-customer"),
    pytest.param(GALAXY_PM, "so_n", 403, id="galaxy-pm-no-customer"),
    pytest.param(PM_B, "so_b", 200, id="pm-b-assigned"),
    pytest.param(PM_B, "so_a", 403, id="pm-b-other-customer"),
    pytest.param(PM_B, "so_n", 403, id="pm-b-no-customer"),
    pytest.param(PGM_1, "so_a", 200, id="pgm-1-union-a"),
    pytest.param(PGM_1, "so_b", 200, id="pgm-1-union-b"),
    pytest.param(PGM_1, "so_n", 403, id="pgm-1-no-customer"),
    pytest.param(PM_OPS, "so_a", 200, id="pm-ops-a"),
    pytest.param(PM_OPS, "so_n", 200, id="pm-ops-no-customer"),
    pytest.param(PM_EMPTY, "so_a", 403, id="pm-empty-assigned-scope-denied"),
    pytest.param(ADMIN_1, "so_n", 200, id="admin-1-no-customer"),
    pytest.param(OPS_1, "so_b", 200, id="ops-1-b"),
    pytest.param(RO_1, "so_b", 200, id="ro-1-b"),
    pytest.param(CAT_1, "so_n", 200, id="cat-1-no-customer"),
    pytest.param(CLIENT, "so_n", 200, id="client-no-customer"),
]


@pytest.mark.parametrize(("caller", "order_key", "expected_status"), _SINGLE_MATRIX)
def test_role_matrix_single_reads(
    as_caller: Any,
    dsql: Any,
    caller: Caller,
    order_key: str,
    expected_status: int,
) -> None:
    """The spec role matrix on direct reads: out-of-scope and no-customer
    orders are 403 with no data; unrestricted callers (and the Client) read
    any order including ``so-n``."""
    layout = _seed_scoped_layout(dsql)
    order_id = layout[order_key]
    _seed_item(dsql, order_id)
    as_caller(caller)
    policy = _install_policy()
    result = _get(order_id)
    if expected_status == 200:
        assert result["statusCode"] == 200
        assert _body(result)["id"] == order_id
        assert _audit_rows(dsql) == []
    else:
        body = _assert_error(result, 403, reason="Forbidden")
        assert order_id not in result["body"]
        assert CUSTOMER_A not in result["body"]
        rows = _audit_rows(dsql)
        assert len(rows) == 1
        _assert_audit_row(
            rows[0],
            action="request.denied",
            outcome="denied",
            target=f"ServiceOrder:{order_id}",
            actor=caller.subject,
        )
        assert body["code"] == "403"
    # Always gate then record decision for an existing order.
    assert len(policy.calls) == 2
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert policy.calls[1]["resource"] == {
        "entityType": "ServiceOrder",
        "entityId": order_id,
    }


# --------------------------------------------------------------------------
# Collection flows and filters
# --------------------------------------------------------------------------


def test_galaxy_pm_list_scoped_totals_and_paging(as_caller: Any, dsql: Any) -> None:
    """The spec scenarios: galaxy-pm lists the 30 customer-a service orders
    with scoped totals, and paging at offset 20 returns 10 with total 30."""
    ids = _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    first = _list("offset=0&limit=50")
    assert first["statusCode"] == 200
    assert first["headers"]["x-total-count"] == "30"
    assert first["headers"]["x-result-count"] == "30"
    items = _body(first)
    assert len(items) == 30
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in items)
    returned = {item["id"] for item in items}
    assert ids["so_b"] not in returned
    assert ids["so_c1"] not in returned
    assert ids["so_n"] not in returned
    assert len(policy.calls) == 1
    assert _audit_rows(dsql) == []

    second = _list("offset=20&limit=10")
    assert second["statusCode"] == 200
    assert second["headers"]["x-total-count"] == "30"
    assert second["headers"]["x-result-count"] == "10"
    page = _body(second)
    assert len(page) == 10
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in page)
    assert len(policy.calls) == 2  # one gate per request


def test_pgm_list_union_of_supervised_customers(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: pgm-1 (supervising pm-1 and pm-2) reads the 50
    service orders of customer-a and customer-b, never cust-1 or no-customer."""
    layout = _seed_scoped_layout(dsql)
    as_caller(PGM_1)
    policy = _install_policy()

    result = _list("limit=100")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "50"
    assert result["headers"]["x-result-count"] == "50"
    items = _body(result)
    assert len(items) == 50
    assert {item["relatedEntity"][0]["id"] for item in items} == {PO_A, PO_B}
    returned = {item["id"] for item in items}
    assert layout["so_c1"] not in returned
    assert layout["so_n"] not in returned
    assert len(policy.calls) == 1
    # The gate decision context carries the supervised union.
    assert policy.calls[0]["context"]["assignedCustomers"] == {
        "set": [{"string": CUSTOMER_A}, {"string": CUSTOMER_B}]
    }
    assert policy.calls[0]["context"]["supervisedPMs"] == {
        "set": [{"string": "pm-1"}, {"string": "pm-2"}]
    }


def test_state_filter_counts_only_visible_orders(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: the state filter counts only visible orders (4
    customer-a `inProgress`, not the 6 customer-b or the 8 no-customer ones)."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _list("state=inProgress")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "4"
    assert result["headers"]["x-result-count"] == "4"
    items = _body(result)
    assert len(items) == 4
    assert all(item["state"] == "inProgress" for item in items)
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in items)
    assert len(policy.calls) == 1

    # Count and page share the same predicate and bound scope parameter.
    count_sql = dsql.sql_for("SELECT COUNT(*) FROM service_order")
    page_sql = dsql.sql_for("LIMIT %s OFFSET %s")
    assert len(count_sql) == 1
    assert len(page_sql) == 1
    count_statement, count_params = count_sql[0]
    page_statement, page_params = page_sql[0]
    assert "EXISTS (SELECT 1 FROM product_order_customer c" in count_statement
    assert "EXISTS (SELECT 1 FROM product_order_customer c" in page_statement
    assert (
        "c.product_order_id::text = service_order.product_order_id" in count_statement
    )
    assert count_params == ("inProgress", [CUSTOMER_A])
    assert page_params is not None
    assert page_params[:2] == count_params
    assert "service_order_item" not in count_statement


def test_empty_scope_short_circuits_without_count_page_or_projection_sql(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario ``pm-empty`` reads an empty page with zero totals;
    the handler short-circuits without count/page or projection SQL."""
    _seed_scoped_layout(dsql)
    as_caller(PM_EMPTY)
    policy = _install_policy()

    result = _list("limit=100")
    assert result["statusCode"] == 200
    assert _body(result) == []
    assert result["headers"]["x-total-count"] == "0"
    assert result["headers"]["x-result-count"] == "0"
    assert dsql.sql_for("FROM service_order") == []
    assert dsql.sql_for("FROM product_order_customer") == []
    assert dsql.sql_for("COUNT(*)") == []
    assert len(policy.calls) == 1
    assert _audit_rows(dsql) == []


# --------------------------------------------------------------------------
# productOrderId filter and the existence oracle
# --------------------------------------------------------------------------


def test_product_order_filter_in_scope_returns_page(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: filtering by an in-scope product order returns the
    page with the scoped predicate applied."""
    ids = _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _list(f"productOrderId={PO_A}&limit=50")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "30"
    assert result["headers"]["x-result-count"] == "30"
    items = _body(result)
    assert len(items) == 30
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in items)
    assert ids["so_b"] not in {item["id"] for item in items}
    # One gate decision and one projection lookup for the filter.
    assert len(policy.calls) == 1
    assert (
        len(dsql.sql_for("FROM product_order_customer WHERE product_order_id = %s"))
        == 1
    )
    assert _audit_rows(dsql) == []


def test_product_order_filter_oracle_unknown_out_of_scope_no_customer_identical_403(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario (T-4): a scoped caller filtering by an unknown,
    out-of-scope or no-customer product order receives the identical 403 body
    and status, with no orders and no count (existence is not disclosed), and
    the handler-side refusal writes the ``request.denied`` audit row."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    out_of_scope = _list(f"productOrderId={PO_B}")
    unknown = _list(f"productOrderId={UNKNOWN_PO_ID}")
    no_customer = _list(f"productOrderId={PO_N}")

    for result in (out_of_scope, unknown, no_customer):
        _assert_error(result, 403, reason="Forbidden")
        assert PO_B not in result["body"]
        assert UNKNOWN_PO_ID not in result["body"]
        assert PO_N not in result["body"]
        assert CUSTOMER_A not in result["body"]
        assert CUSTOMER_B not in result["body"]
    # Identical body and status — the identifier is not echoed.
    assert out_of_scope["body"] == unknown["body"] == no_customer["body"]
    assert out_of_scope["statusCode"] == unknown["statusCode"] == 403
    assert dsql.sql_for("FROM service_order") == []  # no orders and no count
    rows = _audit_rows(dsql)
    assert len(rows) == 3
    for row in rows:
        _assert_audit_row(
            row,
            action="request.denied",
            outcome="denied",
            target="ServiceOrderCollection",
            actor="galaxy-pm",
        )
    assert len(policy.calls) == 3  # one gate decision per refused request


def test_product_order_filter_empty_scope_is_403(as_caller: Any, dsql: Any) -> None:
    """A scoped caller with no assignments filtering by a product order is
    refused 403 (empty scope fails the intersection check)."""
    _seed_scoped_layout(dsql)
    as_caller(PM_EMPTY)
    policy = _install_policy()

    result = _list(f"productOrderId={PO_A}")
    _assert_error(result, 403, reason="Forbidden")
    assert dsql.sql_for("FROM service_order") == []
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target="ServiceOrderCollection",
        actor="pm-empty",
    )
    assert len(policy.calls) == 1


def test_unrestricted_unknown_product_order_filter_returns_empty_200(
    as_caller: Any, dsql: Any
) -> None:
    """Unrestricted callers keep the unchanged empty-200 behaviour for an
    unknown product order filter."""
    _seed_scoped_layout(dsql)
    as_caller(OPS_1)
    policy = _install_policy()

    result = _list(f"productOrderId={UNKNOWN_PO_ID}")
    assert result["statusCode"] == 200
    assert _body(result) == []
    assert result["headers"]["x-total-count"] == "0"
    assert result["headers"]["x-result-count"] == "0"
    assert len(policy.calls) == 1
    assert _audit_rows(dsql) == []


# --------------------------------------------------------------------------
# Scope source and movement
# --------------------------------------------------------------------------


def test_scope_comes_from_product_order_projection_not_service_order_snapshot(
    as_caller: Any, dsql: Any
) -> None:
    """The spec requirement: a service order's own ``relatedParty`` snapshot
    is data, not scope — the product order's current projection keys decide."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    row = next(r for r in dsql.tables["service_order"] if r["id"] == so_a)
    row["order_payload"] = {
        "relatedParty": [
            {"role": "customer", "id": CUSTOMER_B},
            {"role": "customer", "id": "snapshot-customer"},
        ]
    }
    policy = _install_policy()

    as_caller(GALAXY_PM)
    allowed = _get(so_a)
    assert allowed["statusCode"] == 200
    assert _body(allowed)["id"] == so_a
    assert len(policy.calls) == 2
    assert policy.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_A}]
    }
    assert _audit_rows(dsql) == []

    as_caller(PM_B)
    denied = _get(so_a)
    _assert_error(denied, 403, reason="Forbidden")
    assert so_a not in denied["body"]
    assert CUSTOMER_B not in denied["body"]
    assert len(policy.calls) == 4
    # Still the projection's customer-a, never the snapshot's customer-b.
    assert policy.calls[3]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_A}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{so_a}",
        actor="pm-b",
    )


def test_product_order_customer_change_moves_service_orders_with_it(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: a product-order customer change (projection rows
    moved from customer-a to customer-b) moves its service orders on the next
    read — pm-b reads 200 and lists 50, galaxy-pm gets 403 and an empty list."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]

    def move_po_a() -> None:
        dsql.tables["product_order_customer"] = [
            row
            for row in dsql.tables["product_order_customer"]
            if not (
                row["product_order_id"] == PO_A and row["customer_key"] == CUSTOMER_A
            )
        ] + [
            {
                "product_order_id": PO_A,
                "customer_key": CUSTOMER_B,
                "inherited": False,
            }
        ]

    _install_policy()
    move_po_a()

    as_caller(PM_B)
    allowed = _get(so_a)
    assert allowed["statusCode"] == 200
    assert _body(allowed)["id"] == so_a
    listed_b = _list("limit=100")
    assert listed_b["statusCode"] == 200
    assert listed_b["headers"]["x-total-count"] == "50"
    assert listed_b["headers"]["x-result-count"] == "50"
    assert so_a in {item["id"] for item in _body(listed_b)}

    as_caller(GALAXY_PM)
    denied = _get(so_a)
    _assert_error(denied, 403, reason="Forbidden")
    listed_a = _list("limit=100")
    assert listed_a["statusCode"] == 200
    assert _body(listed_a) == []
    assert listed_a["headers"]["x-total-count"] == "0"
    assert listed_a["headers"]["x-result-count"] == "0"
    assert so_a not in {item["id"] for item in _body(listed_a)}


def test_unassignment_removes_access_on_the_next_request(
    as_caller: Any, dsql: Any
) -> None:
    """The spec requirement: assignment changes take effect on the next
    request (the scope is read at decision time, never cached)."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    as_caller(GALAXY_PM)
    policy = _install_policy()

    assert _list("limit=100")["headers"]["x-total-count"] == "30"
    assert _get(so_a)["statusCode"] == 200

    # Unassign galaxy-pm.
    dsql.tables["identity_customer_assignment"] = [
        row
        for row in dsql.tables["identity_customer_assignment"]
        if row["user_id"] != "galaxy-pm"
    ]
    dsql.executed.clear()
    after_list = _list("limit=100")
    assert after_list["statusCode"] == 200
    assert _body(after_list) == []
    assert after_list["headers"]["x-total-count"] == "0"
    assert dsql.sql_for("FROM service_order") == []  # short-circuit, no SQL
    denied = _get(so_a)
    _assert_error(denied, 403, reason="Forbidden")
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{so_a}",
        actor="galaxy-pm",
    )
    assert len(policy.calls) == 6  # initial 1+2; after unassignment 1+2

    # Re-assignment takes effect on the next request too.
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": "galaxy-pm", "customer_key": CUSTOMER_A}],
    )
    assert _list("limit=100")["headers"]["x-total-count"] == "30"
    assert _get(so_a)["statusCode"] == 200


def test_role_change_with_a_fresh_token_is_unrestricted(
    as_caller: Any, dsql: Any
) -> None:
    """A caller who changes from scoped to an unrestricted role (fresh
    token/principal) reads every service order."""
    layout = _seed_scoped_layout(dsql)
    _install_policy()

    as_caller(GALAXY_PM)
    assert _list("limit=100")["headers"]["x-total-count"] == "30"

    as_caller(PM_OPS)  # customerProjectManager + orderOperations → unrestricted
    result = _list("limit=100")
    assert result["headers"]["x-total-count"] == "100"
    assert _get(layout["so_n"])["statusCode"] == 200


# --------------------------------------------------------------------------
# Single read, cancellation and decomposition flows
# --------------------------------------------------------------------------


def test_single_read_assigned_returns_order_with_items(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: galaxy-pm reads an assigned service order → 200 with
    its items; gate then record decision carrying the customer-a key."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    _seed_item(dsql, so_a)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get(so_a)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == so_a
    assert len(body["serviceOrderItem"]) == 1
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["resource"] == {
        "entityType": "ServiceOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in gate["context"]
    assert item["action"]["actionId"] == "readServiceOrderData"
    assert item["resource"] == {"entityType": "ServiceOrder", "entityId": so_a}
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    assert _audit_rows(dsql) == []


def test_single_read_out_of_scope_and_no_customer_are_403_with_no_data(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: another customer's order and a no-customer order are
    403 with no service-order data (targetCustomers carries customer-a / the
    empty set); loaded rows are never serialized on the deny."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    so_n = layout["so_n"]
    _seed_item(dsql, so_a)
    _seed_item(dsql, so_n)
    policy = _install_policy()

    as_caller(PM_B)
    denied_other = _get(so_a)
    body = _assert_error(denied_other, 403, reason="Forbidden")
    assert so_a not in denied_other["body"]
    assert CUSTOMER_A not in denied_other["body"]
    assert "serviceOrderItem" not in body
    assert len(policy.calls) == 2
    assert policy.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_A}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{so_a}",
        actor="pm-b",
    )

    as_caller(GALAXY_PM)
    denied_none = _get(so_n)
    _assert_error(denied_none, 403, reason="Forbidden")
    assert so_n not in denied_none["body"]
    assert len(policy.calls) == 4
    assert policy.calls[3]["context"]["targetCustomers"] == {"set": []}
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{so_n}",
        actor="galaxy-pm",
    )


def test_single_read_unknown_is_404_after_the_gate(as_caller: Any, dsql: Any) -> None:
    """An unknown service order id is 404 after the gate decision only (no
    record decision, no audit row)."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get(UNKNOWN_ID)
    body = _assert_error(result, 404, reason="NotFound")
    assert UNKNOWN_ID not in result["body"]
    assert body["code"] == "404"
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert _audit_rows(dsql) == []


def test_cancellation_read_assigned_is_200(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: galaxy-pm reads the cancellation of their service
    order → 200; gate then record decision on the parent service order."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    cancellation_id = _seed_cancellation(dsql, so_a)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get_cancellation(cancellation_id)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == cancellation_id
    assert body["serviceOrder"]["id"] == so_a
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["resource"]["entityType"] == "ServiceOrderCollection"
    assert item["resource"] == {"entityType": "ServiceOrder", "entityId": so_a}
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    assert _audit_rows(dsql) == []


def test_cancellation_read_out_of_scope_and_no_customer_are_403_no_data(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: cancellations of another customer's order and of a
    no-customer order are 403 with no cancellation data; the audit target is
    the parent service order id."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    so_n = layout["so_n"]
    c_a = _seed_cancellation(dsql, so_a, reason="secret-cancel-reason")
    c_n = _seed_cancellation(dsql, so_n)
    policy = _install_policy()

    as_caller(PM_B)
    denied_other = _get_cancellation(c_a)
    body = _assert_error(denied_other, 403, reason="Forbidden")
    assert c_a not in denied_other["body"]
    assert so_a not in denied_other["body"]
    assert "secret-cancel-reason" not in denied_other["body"]
    assert "cancellationReason" not in body
    assert len(policy.calls) == 2
    assert policy.calls[1]["resource"] == {
        "entityType": "ServiceOrder",
        "entityId": so_a,
    }
    assert policy.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_A}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{so_a}",
        actor="pm-b",
    )

    as_caller(GALAXY_PM)
    denied_none = _get_cancellation(c_n)
    _assert_error(denied_none, 403, reason="Forbidden")
    assert c_n not in denied_none["body"]
    assert so_n not in denied_none["body"]
    assert len(policy.calls) == 4
    assert policy.calls[3]["context"]["targetCustomers"] == {"set": []}
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{so_n}",
        actor="galaxy-pm",
    )


def test_cancellation_read_unknown_is_404_after_the_gate(
    as_caller: Any, dsql: Any
) -> None:
    """An unknown cancellation is 404 after the gate decision only."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get_cancellation(UNKNOWN_ID)
    _assert_error(result, 404, reason="NotFound")
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert _audit_rows(dsql) == []


def test_decomposition_read_assigned_is_200(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: galaxy-pm reads the decomposition status of an
    assigned customer's product order → 200; gate then record decision on
    ``ServiceOrderDecomposition`` keyed by the path product order id."""
    layout = _seed_scoped_layout(dsql)
    _seed_run(dsql, PO_A, status="succeeded", service_order_id=layout["so_a"])
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get_run(PO_A)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["productOrderId"] == PO_A
    assert body["status"] == "succeeded"
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["resource"]["entityType"] == "ServiceOrderCollection"
    assert item["resource"] == {
        "entityType": "ServiceOrderDecomposition",
        "entityId": PO_A,
    }
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    assert _audit_rows(dsql) == []


def test_decomposition_read_out_of_scope_and_no_customer_are_403_no_run_record(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: decomposition runs of another customer's product
    order and of a no-customer product order are 403 with no run record or
    failure report."""
    _seed_scoped_layout(dsql)
    _seed_run(
        dsql,
        PO_B,
        status="failed",
        failure_report={
            "productOrderItemId": "1",
            "reasonCode": "NO_ACTIVE_RULE",
            "reason": "secret-failure-reason",
        },
    )
    _seed_run(dsql, PO_N)
    policy = _install_policy()

    as_caller(GALAXY_PM)
    denied_other = _get_run(PO_B)
    body = _assert_error(denied_other, 403, reason="Forbidden")
    assert PO_B not in denied_other["body"]
    assert "failureReport" not in body
    assert "productOrderId" not in body
    assert "secret-failure-reason" not in denied_other["body"]
    assert len(policy.calls) == 2
    assert policy.calls[1]["resource"] == {
        "entityType": "ServiceOrderDecomposition",
        "entityId": PO_B,
    }
    assert policy.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_B}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrderDecomposition:{PO_B}",
        actor="galaxy-pm",
    )

    denied_none = _get_run(PO_N)
    _assert_error(denied_none, 403, reason="Forbidden")
    assert PO_N not in denied_none["body"]
    assert len(policy.calls) == 4
    assert policy.calls[3]["context"]["targetCustomers"] == {"set": []}
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrderDecomposition:{PO_N}",
        actor="galaxy-pm",
    )


def test_decomposition_read_unknown_is_404_after_the_gate(
    as_caller: Any, dsql: Any
) -> None:
    """An unknown decomposition run is 404 after the gate decision only."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get_run(UNKNOWN_ID)
    _assert_error(result, 404, reason="NotFound")
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert _audit_rows(dsql) == []


# --------------------------------------------------------------------------
# VP call counts and malformed path ids
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected_status"),
    [
        pytest.param(f"{COLLECTION}/not-a-uuid", 404, id="service-order"),
        pytest.param(f"{BASE}/cancelServiceOrder/not-a-uuid", 404, id="cancellation"),
        pytest.param(f"{BASE}/decomposition/not-a-uuid", 400, id="decomposition"),
    ],
)
def test_malformed_path_ids_make_zero_policy_calls_and_zero_sql(
    as_caller: Any, dsql: Any, path: str, expected_status: int
) -> None:
    """Parse/validate first: a malformed path id is a 404 (or the 400 for the
    ``productOrderId`` path) with 0 policy calls and 0 SQL."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _request("GET", path)
    body = _assert_error(result, expected_status, reason=None)
    assert body["code"] == str(expected_status)
    assert policy.calls == []
    assert dsql.executed == []


def test_policy_call_counts_are_exact_per_read_group(as_caller: Any, dsql: Any) -> None:
    """The NFR: exactly 1 decision per collection read, 2 per single/sub-
    resource read (gate + record), and a denied record read aborts after 2."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    _seed_item(dsql, so_a)
    c_a = _seed_cancellation(dsql, so_a)
    _seed_run(dsql, PO_A, service_order_id=so_a)
    policy = _install_policy()

    as_caller(GALAXY_PM)
    assert _list().get("statusCode") == 200
    assert len(policy.calls) == 1
    assert _get(so_a)["statusCode"] == 200
    assert len(policy.calls) == 3  # 1 + 2
    assert _get_cancellation(c_a)["statusCode"] == 200
    assert len(policy.calls) == 5  # + 2
    assert _get_run(PO_A)["statusCode"] == 200
    assert len(policy.calls) == 7  # + 2

    # A denied record decision aborts after the gate + record pair.
    as_caller(PM_B)
    denied = _get(so_a)
    assert denied["statusCode"] == 403
    assert len(policy.calls) == 9  # + 2, no third call
    assert all(
        call["action"]["actionId"] == "readServiceOrderData" for call in policy.calls
    )


# --------------------------------------------------------------------------
# DSQL round-trip budget
# --------------------------------------------------------------------------


def _count_non_item_queries(dsql: Any) -> list[tuple[str, Any]]:
    return [
        entry
        for entry in dsql.executed
        if "FROM service_order_item WHERE service_order_id = %s" not in entry[0]
    ]


def _directory_query_count(dsql: Any) -> int:
    return len(
        [
            entry
            for entry in dsql.executed
            if "identity_customer_assignment" in entry[0]
            or "identity_program_assignment" in entry[0]
        ]
    )


def test_dsql_round_trip_budget_and_no_per_row_customer_lookup(
    as_caller: Any, dsql: Any
) -> None:
    """The NFR round-trip budget (design › Data model §3): a collection read
    uses 2 directory reads + count + page (≤5 for a PM; the two full
    customer_scope resolutions add 6 directory reads for a supervised PGM),
    single reads ≤8 (≤12 PGM), cancellation ≤8 (≤12 PGM), decomposition ≤8
    (≤12 PGM), and collections never issue a per-row customer lookup."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    _seed_item(dsql, so_a)
    c_a = _seed_cancellation(dsql, so_a)
    _seed_run(dsql, PO_A, service_order_id=so_a)
    _install_policy()

    as_caller(GALAXY_PM)
    dsql.executed.clear()
    assert _list("limit=50")["statusCode"] == 200
    non_item = _count_non_item_queries(dsql)
    assert _directory_query_count(dsql) == 2
    assert len(non_item) == 4
    assert len(non_item) <= 5
    # No per-row customer lookup on the collection (the scoped predicate only
    # references the projection inside its EXISTS subquery).
    per_row_lookup = (
        "SELECT customer_key FROM product_order_customer WHERE product_order_id = %s"
    )
    assert dsql.sql_for(per_row_lookup) == []
    # Count and page share one scope predicate and bound parameter.
    count_statement, count_params = dsql.sql_for("SELECT COUNT(*) FROM service_order")[
        0
    ]
    assert count_params == ([CUSTOMER_A],)
    assert "EXISTS (SELECT 1 FROM product_order_customer c" in count_statement
    page_statement, page_params = dsql.sql_for("LIMIT %s OFFSET %s")[0]
    assert page_params is not None
    assert page_params[:1] == count_params
    assert "EXISTS (SELECT 1 FROM product_order_customer c" in page_statement

    dsql.executed.clear()
    assert _get(so_a)["statusCode"] == 200
    assert len(dsql.executed) == 5
    assert len(dsql.executed) <= 8
    assert _directory_query_count(dsql) == 2
    projection_lookups = dsql.sql_for(
        "FROM product_order_customer WHERE product_order_id = %s"
    )
    assert len(projection_lookups) == 1

    dsql.executed.clear()
    assert _get_cancellation(c_a)["statusCode"] == 200
    assert len(dsql.executed) == 5
    assert len(dsql.executed) <= 8
    assert _directory_query_count(dsql) == 2
    assert (
        len(dsql.sql_for("FROM product_order_customer WHERE product_order_id = %s"))
        == 1
    )

    dsql.executed.clear()
    assert _get_run(PO_A)["statusCode"] == 200
    assert len(dsql.executed) == 4
    assert len(dsql.executed) <= 8
    assert _directory_query_count(dsql) == 2
    assert (
        len(dsql.sql_for("FROM product_order_customer WHERE product_order_id = %s"))
        == 1
    )

    as_caller(PGM_1)
    dsql.executed.clear()
    assert _get(so_a)["statusCode"] == 200
    # Each of the two customer_scope resolutions (gate + record) issues own
    # assignments + supervised PMs + their customers union = 3 reads.
    assert _directory_query_count(dsql) == 6
    assert len(dsql.executed) == 9
    assert len(dsql.executed) <= 12

    dsql.executed.clear()
    assert _get_run(PO_A)["statusCode"] == 200
    assert _directory_query_count(dsql) == 6
    assert len(dsql.executed) == 8
    assert len(dsql.executed) <= 12

    dsql.executed.clear()
    assert _list("limit=50")["statusCode"] == 200
    non_item = _count_non_item_queries(dsql)
    assert _directory_query_count(dsql) == 6
    assert len(non_item) == 8
    assert dsql.sql_for(per_row_lookup) == []


# --------------------------------------------------------------------------
# 503 injection per handler group (gate before load; item-only on_call=2)
# --------------------------------------------------------------------------


_GATE_GROUPS = [
    pytest.param("list", id="list"),
    pytest.param("single", id="single"),
    pytest.param("cancellation", id="cancellation"),
    pytest.param("decomposition", id="decomposition"),
]


def _gate_group_request(dsql: Any, group: str) -> tuple[dict[str, Any], list[str]]:
    """Seed and issue one read of a handler group; return (result, forbidden
    SQL fragments that prove no load happened after the gate outage)."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    if group == "list":
        result = _list("limit=50")
        return result, ["FROM service_order", "FROM product_order_customer"]
    if group == "single":
        _seed_item(dsql, so_a)
        return _get(so_a), ["FROM service_order", "FROM product_order_customer"]
    if group == "cancellation":
        c_a = _seed_cancellation(dsql, so_a)
        return (
            _get_cancellation(c_a),
            ["FROM service_order_cancellation", "FROM product_order_customer"],
        )
    _seed_run(dsql, PO_A, service_order_id=so_a)
    return (
        _get_run(PO_A),
        ["FROM decomposition_run", "FROM product_order_customer"],
    )


@pytest.mark.parametrize("group", _GATE_GROUPS)
def test_gate_outage_is_503_before_load_for_every_read_group(
    as_caller: Any, dsql: Any, group: str
) -> None:
    """A gate outage fails closed: 503 PolicyServiceUnavailable with a
    ``request.unavailable`` audit row, one policy call, and no order-load SQL."""
    as_caller(GALAXY_PM)
    policy = _install_policy(raises=RuntimeError("VP timeout"))

    result, forbidden = _gate_group_request(dsql, group)
    body = _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"] == {
        "entityType": "ServiceOrderCollection",
        "entityId": "collection",
    }
    for fragment in forbidden:
        assert dsql.sql_for(fragment) == []
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target="ServiceOrderCollection",
        actor="galaxy-pm",
    )


_ITEM_GROUPS = [
    pytest.param("single", id="single"),
    pytest.param("cancellation", id="cancellation"),
    pytest.param("decomposition", id="decomposition"),
]


def _item_group_request(
    dsql: Any, group: str
) -> tuple[dict[str, Any], str, tuple[str, ...], tuple[str, ...]]:
    """Seed one read group with recognizable secret data; return (result,
    expected audit target, forbidden in the response, forbidden in the logs).

    The response must not carry any order data (ids, customer keys, payload
    strings). The logs legitimately carry the target ``resource:id`` (design ›
    Handlers › Logging), so the log check covers payload/customer/id strings
    other than the resource id itself."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    row = next(r for r in dsql.tables["service_order"] if r["id"] == so_a)
    row["description"] = "secret-order-description"
    row["category"] = "enterprise-secret"
    row["order_payload"] = {
        "externalId": "secret-external-id",
        "relatedParty": [{"role": "customer", "id": CUSTOMER_A}],
    }
    _seed_item(dsql, so_a, item_id="secret-item-id")
    log_forbidden = (*_secrets(), "secret-cancel-reason", "secret-failure-reason")
    if group == "single":
        return (
            _get(so_a),
            f"ServiceOrder:{so_a}",
            (so_a, *_secrets()),
            log_forbidden,
        )
    if group == "cancellation":
        c_a = _seed_cancellation(dsql, so_a, reason="secret-cancel-reason")
        return (
            _get_cancellation(c_a),
            f"ServiceOrder:{so_a}",
            (so_a, c_a, "secret-cancel-reason", *_secrets()),
            log_forbidden,
        )
    _seed_run(
        dsql,
        PO_A,
        status="failed",
        service_order_id=so_a,
        failure_report={
            "productOrderItemId": "1",
            "reasonCode": "NO_ACTIVE_RULE",
            "reason": "secret-failure-reason",
        },
    )
    return (
        _get_run(PO_A),
        f"ServiceOrderDecomposition:{PO_A}",
        (PO_A, "secret-failure-reason", "failureReport", *_secrets()),
        log_forbidden,
    )


@pytest.mark.parametrize("group", _ITEM_GROUPS)
def test_item_decision_outage_discards_loaded_rows_and_logs_no_order_data(
    as_caller: Any,
    dsql: Any,
    caplog: pytest.LogCaptureFixture,
    group: str,
) -> None:
    """An item-only outage (``on_call=2``) fails closed after the gate allowed:
    503 PolicyServiceUnavailable, 2 policy calls, the loaded rows discarded
    (no order data in the body and none in the refusal logs), and a
    ``request.unavailable`` audit row for the record target."""
    as_caller(GALAXY_PM)
    policy = _install_policy(fail_on_call=2)

    with caplog.at_level(logging.WARNING, logger="galaxy_common.policy"):
        result, audit_target, response_forbidden, log_forbidden = _item_group_request(
            dsql, group
        )

    body = _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert len(policy.calls) == 2
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert policy.calls[1]["resource"]["entityType"] in (
        "ServiceOrder",
        "ServiceOrderDecomposition",
    )
    for secret in response_forbidden:
        assert secret not in result["body"]
    assert "serviceOrderItem" not in body
    assert "relatedEntity" not in body
    for record in caplog.records:
        text = _record_text(record)
        for secret in log_forbidden:
            assert secret not in text
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target=audit_target,
        actor="galaxy-pm",
    )


# --------------------------------------------------------------------------
# TM-02 failure matrix
# --------------------------------------------------------------------------


def test_filter_refusal_audit_insert_failure_is_contained_500_refusal_stands(
    as_caller: Any, dsql: Any
) -> None:
    """TM-02 / TM-05: when the filter refusal's audit insert fails, the
    request is a contained generic 500 with no orders, count or order data —
    the refusal still stands (never a success path)."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()
    dsql._fail_on = "INSERT INTO identity_audit_entry"

    result = _list(f"productOrderId={PO_B}")

    body = _assert_error(result, 500, status_field=False)
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"
    assert PO_B not in result["body"]
    assert CUSTOMER_B not in result["body"]
    assert CUSTOMER_A not in result["body"]
    assert "serviceOrder" not in result["body"]
    # The refusal stands: no orders/count were loaded.
    assert dsql.sql_for("FROM service_order") == []
    assert _audit_rows(dsql) == []
    assert len(policy.calls) == 1


def test_handler_side_scope_lookup_failure_is_503_policy_unavailable_no_audit_row(
    as_caller: Any, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TM-02: a handler-side ``order_scope.customer_scope_for_reads`` failure
    maps to 503 PolicyServiceUnavailable with no audit row (the failing
    directory holds the audit table), after the gate allowed."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("directory unavailable")

    monkeypatch.setattr("galaxy_common.order_scope.customer_scope", fail)

    plain = _list("limit=100")
    body = _assert_error(plain, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ServiceOrderCollection"
    assert dsql.sql_for("FROM service_order") == []
    assert _audit_rows(dsql) == []

    # With a productOrderId filter the scope lookup runs before the filter
    # projection lookup.
    dsql.executed.clear()
    filtered = _list(f"productOrderId={PO_A}")
    _assert_error(filtered, 503, reason="PolicyServiceUnavailable")
    assert dsql.sql_for("FROM product_order_customer") == []
    assert dsql.sql_for("FROM service_order") == []
    assert _audit_rows(dsql) == []
    assert len(policy.calls) == 2


@pytest.mark.parametrize("group", _GATE_GROUPS)
def test_directory_failure_inside_authorize_is_503_policy_unavailable_with_audit_row(
    as_caller: Any, dsql: Any, group: str
) -> None:
    """TM-02: the identity-directory read failing inside ``authorize()`` takes
    the fail-closed path — 0 VP calls, 503 PolicyServiceUnavailable, one
    ``request.unavailable`` audit row, and no order-load SQL."""
    as_caller(GALAXY_PM)
    policy = _install_policy()
    dsql._fail_on = "identity_customer_assignment"

    result, forbidden = _gate_group_request(dsql, group)

    body = _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert policy.calls == []  # directory failure short-circuits before VP
    for fragment in forbidden:
        assert dsql.sql_for(fragment) == []
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target="ServiceOrderCollection",
        actor="galaxy-pm",
    )


def test_directory_and_audit_failure_inside_authorize_is_contained_500(
    as_caller: Any, dsql: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TM-02 / TM-05: when the same directory outage also breaks the audit
    write, the failure is the contained generic 500 and the request stays
    denied (0 VP calls, no order data)."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    original = dsql.execute

    def execute(sql: str, params: Any = None) -> Any:
        if "identity_customer_assignment" in sql or "identity_audit_entry" in sql:
            dsql.executed.append((sql, params))
            raise RuntimeError("DSQL unavailable")
        return original(sql, params)

    monkeypatch.setattr(dsql, "execute", execute)

    result = _list("limit=50")
    body = _assert_error(result, 500, status_field=False)
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"
    assert policy.calls == []
    assert dsql.sql_for("FROM service_order") == []
    assert _audit_rows(dsql) == []


_ORDER_STORE_GROUPS = [
    pytest.param("list", "FROM service_order", id="list"),
    pytest.param("single", "FROM service_order WHERE id = %s", id="single"),
    pytest.param("cancellation", "FROM service_order_cancellation", id="cancellation"),
    pytest.param("decomposition", "FROM decomposition_run", id="decomposition"),
]


@pytest.mark.parametrize(("group", "fragment"), _ORDER_STORE_GROUPS)
def test_order_store_dsql_failure_is_503_service_unavailable(
    as_caller: Any,
    dsql: Any,
    monkeypatch: pytest.MonkeyPatch,
    group: str,
    fragment: str,
) -> None:
    """TM-02: an order-store DSQL failure (``psycopg.OperationalError``) maps
    through the existing ``map_exception`` to 503 ``ServiceUnavailable`` (not
    ``PolicyServiceUnavailable``), with no count, no order data and no audit
    row; the gate decision already allowed."""
    as_caller(GALAXY_PM)
    policy = _install_policy()
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    if group == "list":
        request = lambda: _list("limit=50")
    elif group == "single":
        _seed_item(dsql, so_a)
        request = lambda: _get(so_a)
    elif group == "cancellation":
        c_a = _seed_cancellation(dsql, so_a)
        request = lambda: _get_cancellation(c_a)
    else:
        _seed_run(dsql, PO_A, service_order_id=so_a)
        request = lambda: _get_run(PO_A)

    original = dsql.execute

    def execute(sql: str, params: Any = None) -> Any:
        if fragment in sql:
            dsql.executed.append((sql, params))
            raise psycopg.OperationalError("connection lost")
        return original(sql, params)

    monkeypatch.setattr(dsql, "execute", execute)

    result = request()
    body = _assert_error(result, 503, reason="ServiceUnavailable")
    assert body["status"] == "503"
    assert so_a not in result["body"]
    assert CUSTOMER_A not in result["body"]
    assert len(policy.calls) == 1  # gate allowed; load failed before any item call
    assert _audit_rows(dsql) == []


# --------------------------------------------------------------------------
# Refusal integrity and refusal logs
# --------------------------------------------------------------------------


def test_refusal_bodies_are_tmf_error_only_with_no_data_and_correlated(
    as_caller: Any, dsql: Any
) -> None:
    """Refusal integrity (T-16): every 403 and 503 body has TMF ``Error`` keys
    only, no order/external/customer/item substrings, no count headers, and
    echoes the correlation id; the matching audit row carries that correlation
    id."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    so_n = layout["so_n"]
    row = next(r for r in dsql.tables["service_order"] if r["id"] == so_a)
    row["description"] = "secret-order-description"
    row["category"] = "enterprise-secret"
    row["order_payload"] = {
        "externalId": "secret-external-id",
        "relatedParty": [{"role": "customer", "id": CUSTOMER_B}],
    }
    _seed_item(dsql, so_a, item_id="secret-item-id")
    c_a = _seed_cancellation(dsql, so_a, reason="secret-cancel-reason")
    _seed_run(
        dsql,
        PO_A,
        status="failed",
        failure_report={"reason": "secret-failure-reason"},
    )
    _seed_run(dsql, PO_B, status="failed")
    _install_policy()

    as_caller(PM_B)
    header = {"X-Correlation-Id": "corr-refusal-403"}
    single = _get(so_a, headers=header)
    _assert_error(single, 403, reason="Forbidden")
    assert _head(single)["x-correlation-id"] == "corr-refusal-403"
    assert so_a not in single["body"]
    for secret in (*_secrets(), "secret-cancel-reason"):
        assert secret not in single["body"]

    cancelled = _get_cancellation(c_a, headers={"X-Correlation-Id": "corr-refusal-c"})
    _assert_error(cancelled, 403, reason="Forbidden")
    assert _head(cancelled)["x-correlation-id"] == "corr-refusal-c"
    assert c_a not in cancelled["body"]
    assert so_a not in cancelled["body"]
    for secret in _secrets():
        assert secret not in cancelled["body"]

    decomposed = _get_run(PO_A, headers={"X-Correlation-Id": "corr-refusal-d"})
    _assert_error(decomposed, 403, reason="Forbidden")
    assert _head(decomposed)["x-correlation-id"] == "corr-refusal-d"
    assert PO_A not in decomposed["body"]
    for secret in (*_secrets(), "secret-failure-reason"):
        assert secret not in decomposed["body"]

    as_caller(GALAXY_PM)
    filtered = _list(
        f"productOrderId={PO_B}", headers={"X-Correlation-Id": "corr-refusal-f"}
    )
    _assert_error(filtered, 403, reason="Forbidden")
    assert _head(filtered)["x-correlation-id"] == "corr-refusal-f"
    assert PO_B not in filtered["body"]
    assert CUSTOMER_B not in filtered["body"]

    no_customer = _get(so_n, headers={"X-Correlation-Id": "corr-refusal-n"})
    _assert_error(no_customer, 403, reason="Forbidden")
    assert so_n not in no_customer["body"]
    assert CUSTOMER_A not in no_customer["body"]

    rows = _audit_rows(dsql)
    assert len(rows) == 5
    assert [row["correlation_id"] for row in rows] == [
        "corr-refusal-403",
        "corr-refusal-c",
        "corr-refusal-d",
        "corr-refusal-f",
        "corr-refusal-n",
    ]
    assert all(row["action"] == "request.denied" for row in rows)
    assert all(row["outcome"] == "denied" for row in rows)
    assert rows[0]["target"] == f"ServiceOrder:{so_a}"
    assert rows[1]["target"] == f"ServiceOrder:{so_a}"
    assert rows[2]["target"] == f"ServiceOrderDecomposition:{PO_A}"
    assert rows[3]["target"] == "ServiceOrderCollection"
    assert rows[4]["target"] == f"ServiceOrder:{so_n}"

    # 503 scenario: gate outage with its own correlation id.
    outage_policy = _install_policy(raises=RuntimeError("VP timeout"))
    outage = _list(headers={"X-Correlation-Id": "corr-refusal-503"})
    outage_body = _assert_error(outage, 503, reason="PolicyServiceUnavailable")
    assert _head(outage)["x-correlation-id"] == "corr-refusal-503"
    assert len(outage_policy.calls) == 1
    for secret in (*_secrets(), "secret-cancel-reason"):
        assert secret not in outage["body"]
    assert "serviceOrder" not in outage_body
    rows = _audit_rows(dsql)
    assert len(rows) == 6
    _assert_audit_row(
        rows[5],
        action="request.unavailable",
        outcome="failed",
        target="ServiceOrderCollection",
        actor="galaxy-pm",
    )
    assert rows[5]["correlation_id"] == "corr-refusal-503"


def test_refusal_logs_carry_action_target_principal_and_never_order_data(
    as_caller: Any, dsql: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Refusal logs carry only action, target and principal (plus the
    platform's correlation id) and never order payload, items, relatedParty,
    customer keys or external ids; the correlation id is echoed on the
    response and written to the audit row."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    row = next(r for r in dsql.tables["service_order"] if r["id"] == so_a)
    row["description"] = "secret-order-description"
    row["category"] = "enterprise-secret"
    row["order_payload"] = {
        "externalId": "secret-external-id",
        "relatedParty": [{"role": "customer", "id": CUSTOMER_A}],
    }
    _seed_item(dsql, so_a, item_id="secret-item-id")
    _install_policy()

    # The platform's CorrelationFilter stamps the active correlation id on
    # every record (attached here to the capture handler, like the delivered
    # sample-handler test).
    correlation_filter = CorrelationFilter()
    caplog.handler.addFilter(correlation_filter)
    try:
        as_caller(PM_B)
        with caplog.at_level(logging.WARNING, logger="galaxy_common.policy"):
            denied = _get(so_a, headers={"X-Correlation-Id": "corr-log-403"})
        _assert_error(denied, 403, reason="Forbidden")
        assert _head(denied)["x-correlation-id"] == "corr-log-403"
        denials = [
            record
            for record in caplog.records
            if record.name == "galaxy_common.policy"
            and record.getMessage() == "authorization denied"
        ]
        assert len(denials) == 1
        record = denials[0]
        attrs = _custom_log_attrs(record)
        assert attrs["action"] == "readServiceOrderData"
        assert attrs["target"] == f"ServiceOrder:{so_a}"
        assert attrs["principal"] == "pm-b"
        assert attrs["correlation_id"] == "corr-log-403"
        assert set(attrs) <= {"action", "target", "principal", "correlation_id"}
        text = _record_text(record)
        for secret in _secrets():
            assert secret not in text
        # Only the resource id in the target is allowed; the payload never is.
        assert "secret-order-description" not in text
        assert CUSTOMER_A not in text
        assert "secret-external-id" not in text
    finally:
        caplog.handler.removeFilter(correlation_filter)

    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{so_a}",
        actor="pm-b",
    )
    assert rows[0]["correlation_id"] == "corr-log-403"

    # The handler-side productOrderId filter refusal log has the same shape.
    caplog.clear()
    caplog.handler.addFilter(correlation_filter)
    try:
        as_caller(GALAXY_PM)
        with caplog.at_level(logging.WARNING, logger="service_ordering.orders"):
            filtered = _list(
                f"productOrderId={PO_B}",
                headers={"X-Correlation-Id": "corr-log-filter"},
            )
        _assert_error(filtered, 403, reason="Forbidden")
        assert _head(filtered)["x-correlation-id"] == "corr-log-filter"
        refusals = [
            rec
            for rec in caplog.records
            if rec.name == "service_ordering.orders"
            and rec.getMessage() == "authorization denied"
        ]
        assert len(refusals) == 1
        attrs = _custom_log_attrs(refusals[0])
        assert attrs["action"] == "request.denied"
        assert attrs["target"] == "ServiceOrderCollection"
        assert attrs["principal"] == "galaxy-pm"
        assert attrs["correlation_id"] == "corr-log-filter"
        assert set(attrs) <= {"action", "target", "principal", "correlation_id"}
        text = _record_text(refusals[0])
        for secret in _secrets():
            assert secret not in text
    finally:
        caplog.handler.removeFilter(correlation_filter)
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target="ServiceOrderCollection",
        actor="galaxy-pm",
    )
    assert rows[1]["correlation_id"] == "corr-log-filter"


def test_outage_logs_carry_action_target_and_correlation_and_no_order_data(
    as_caller: Any, dsql: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Outage logs (gate and item-only) carry action and target with the
    correlation id (echoed and audited) and never order payload, items,
    relatedParty, customer keys or external ids."""
    layout = _seed_scoped_layout(dsql)
    so_a = layout["so_a"]
    row = next(r for r in dsql.tables["service_order"] if r["id"] == so_a)
    row["description"] = "secret-order-description"
    row["category"] = "enterprise-secret"
    row["order_payload"] = {
        "externalId": "secret-external-id",
        "relatedParty": [{"role": "customer", "id": CUSTOMER_A}],
    }
    _seed_item(dsql, so_a, item_id="secret-item-id")
    _install_policy(fail_on_call=2)

    correlation_filter = CorrelationFilter()
    caplog.handler.addFilter(correlation_filter)
    try:
        as_caller(GALAXY_PM)
        with caplog.at_level(logging.WARNING, logger="galaxy_common.policy"):
            result = _get(so_a, headers={"X-Correlation-Id": "corr-log-503"})
        _assert_error(result, 503, reason="PolicyServiceUnavailable")
        assert _head(result)["x-correlation-id"] == "corr-log-503"
        unavailable = [
            rec
            for rec in caplog.records
            if rec.name == "galaxy_common.policy"
            and rec.getMessage() == "authorization decision unavailable; failing closed"
        ]
        assert len(unavailable) == 1
        attrs = _custom_log_attrs(unavailable[0])
        assert attrs["action"] == "readServiceOrderData"
        assert attrs["target"] == f"ServiceOrder:{so_a}"
        assert attrs["correlation_id"] == "corr-log-503"
        assert set(attrs) <= {"action", "target", "principal", "correlation_id"}
        for record in caplog.records:
            text = _record_text(record)
            for secret in _secrets():
                assert secret not in text
    finally:
        caplog.handler.removeFilter(correlation_filter)
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target=f"ServiceOrder:{so_a}",
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == "corr-log-503"
