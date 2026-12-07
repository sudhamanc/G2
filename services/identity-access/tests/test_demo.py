"""Unit tests for the ``demoCustomer`` / ``demoCustomerRecord`` handlers (4.6).

A Cedar-like fake policy client mirrors the design's demo policies so the
two-layer IDOR control is exercised end to end: collection decisions +
handler row filtering on the typed ``customer_key`` column, and per-item
decisions with ``targetCustomer``. Covers the task's verify criterion: a PM
sees only assigned customers' items, an unassigned item → 403 with no item
data, an admin sees all, and a ``customer=`` filter on an unassigned customer
→ 403.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from galaxy_common.auth import use_caller
from galaxy_common.handler import TmfRequest, parse_request
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from identity_access_fakedb import FakeDSQL
from identity_access_principals import ADMIN, M2M, PM

from identity_access import deps
from identity_access.demo import (
    get_demo_customer_record,
    list_demo_customer_record,
)


class CedarLikePolicyClient:
    """Mirrors the design's Cedar policies for the demo resources.

    admin → allow everything (``adminFullAccess``); PM → ``readDemoCollection``
    and ``readDemoRecord`` only for assigned customers
    (``pmReadAssignedDemoRecord``); M2M client → ``readDemoCollection`` only
    (``m2mReadDemoCollection``); anyone else → deny (Cedar is default-deny).
    """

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
                "principal": principal,
                "action": action,
                "context": context,
                "entities": entities,
            }
        )
        action_id = action["actionId"]
        if principal["entityType"] == "Client":
            decision = "ALLOW" if action_id == "readDemoCollection" else "IMPLICIT_DENY"
            return IsAuthorizedResult(decision=decision)

        roles: set[str] = set()
        if entities:
            for item in (
                entities[0].get("attributes", {}).get("roles", {}).get("set", [])
            ):
                roles.add(item["string"])
        if "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")
        if action_id == "readDemoCollection":
            return IsAuthorizedResult(decision="ALLOW")
        if action_id == "readDemoRecord":
            target = context.get("targetCustomer", {}).get("string")
            assigned = {
                item["string"]
                for item in context.get("assignedCustomers", {}).get("set", [])
            }
            if target is not None and target in assigned:
                return IsAuthorizedResult(decision="ALLOW")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


@pytest.fixture
def cedar_vp() -> CedarLikePolicyClient:
    client = CedarLikePolicyClient()
    deps.set_vp_client(client)
    return client


def _request(method: str, path: str, *, query_string: str = "") -> TmfRequest:
    return parse_request(
        make_api_event(method=method, path=path, query_string=query_string)
    )


def _seed_demo(dsql: FakeDSQL) -> tuple[uuid.UUID, uuid.UUID]:
    dsql.seed(
        "identity_demo_customer",
        [
            {"id": uuid.uuid4(), "customer_key": "customer-a", "name": "Customer A"},
            {"id": uuid.uuid4(), "customer_key": "customer-b", "name": "Customer B"},
        ],
    )
    rec_a = uuid.uuid4()
    rec_b = uuid.uuid4()
    dsql.seed(
        "identity_demo_customer_record",
        [
            {
                "id": rec_a,
                "customer_key": "customer-a",
                "title": "A record",
                "payload": None,
                "created_at": "2026-12-04T10:00:00+00:00",
            },
            {
                "id": rec_b,
                "customer_key": "customer-b",
                "title": "B record",
                "payload": None,
                "created_at": "2026-12-04T10:00:00+00:00",
            },
        ],
    )
    # The PM is assigned to customer-a only.
    dsql.seed(
        "identity_customer_assignment",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "pm-sub",
                "customer_key": "customer-a",
                "assigned_at": "2026-12-04T09:00:00+00:00",
            }
        ],
    )
    return rec_a, rec_b


def test_pm_sees_only_assigned_customers(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    _seed_demo(dsql)
    with use_caller(PM):
        resp = list_demo_customer_record(_request("GET", "/demoCustomerRecord"))
    assert [item["customer"]["id"] for item in resp.body] == ["customer-a"]
    assert resp.headers["X-Total-Count"] == "1"
    assert resp.headers["X-Result-Count"] == "1"


def test_pm_unassigned_item_403_with_no_item_data(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    _rec_a, rec_b = _seed_demo(dsql)
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        get_demo_customer_record(_request("GET", f"/demoCustomerRecord/{rec_b}"))
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    # The per-item decision carried the item's customer as targetCustomer.
    last = cedar_vp.calls[-1]
    assert last["action"]["actionId"] == "readDemoRecord"
    assert last["context"]["targetCustomer"] == {"string": "customer-b"}


def test_admin_sees_all_customers(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    _seed_demo(dsql)
    with use_caller(ADMIN):
        resp = list_demo_customer_record(_request("GET", "/demoCustomerRecord"))
    assert {item["customer"]["id"] for item in resp.body} == {
        "customer-a",
        "customer-b",
    }


def test_pm_customer_filter_on_unassigned_customer_403(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    _seed_demo(dsql)
    with use_caller(PM), pytest.raises(TmfApiError) as exc_info:
        list_demo_customer_record(
            _request("GET", "/demoCustomerRecord", query_string="customer=customer-b")
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION


def test_pm_customer_filter_on_assigned_customer_ok(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    _seed_demo(dsql)
    with use_caller(PM):
        resp = list_demo_customer_record(
            _request("GET", "/demoCustomerRecord", query_string="customer=customer-a")
        )
    assert [item["customer"]["id"] for item in resp.body] == ["customer-a"]


def test_pm_assigned_to_two_customers_filter_narrows(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    """ICA-07: a PM assigned to **both** customers who filters by one of them
    gets only that customer's records — the contract's "Filter by customer
    key" is honoured in the PM branch too (previously the filter was ignored
    whenever row filtering applied)."""
    _seed_demo(dsql)
    # Extend the PM's assignments to customer-b as well.
    dsql.seed(
        "identity_customer_assignment",
        [
            {
                "id": uuid.uuid4(),
                "user_id": "pm-sub",
                "customer_key": "customer-b",
                "assigned_at": "2026-12-04T09:00:00+00:00",
            }
        ],
    )
    with use_caller(PM):
        unfiltered = list_demo_customer_record(_request("GET", "/demoCustomerRecord"))
        narrowed = list_demo_customer_record(
            _request("GET", "/demoCustomerRecord", query_string="customer=customer-a")
        )
    # Without the filter the PM sees both customers' records.
    assert {item["customer"]["id"] for item in unfiltered.body} == {
        "customer-a",
        "customer-b",
    }
    assert unfiltered.headers["X-Total-Count"] == "2"
    # With the filter, only customer-a's records — even though the PM is
    # assigned to both.
    assert [item["customer"]["id"] for item in narrowed.body] == ["customer-a"]
    assert narrowed.headers["X-Total-Count"] == "1"


def test_list_demo_customer_record_pushes_filter_and_paging_into_sql(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    """ICA-09: the record list runs filtering and paging in parameterized SQL
    (``WHERE customer_key = ANY(%s)`` + LIMIT/OFFSET, index 0012) — no
    unbounded full-table scan with in-memory filtering."""
    _seed_demo(dsql)
    with use_caller(PM):
        resp = list_demo_customer_record(
            _request(
                "GET", "/demoCustomerRecord", query_string="customer=customer-a&limit=1"
            )
        )
    assert len(resp.body) == 1
    # The parameterized ANY query ran (with the customer key as a parameter).
    any_queries = dsql.sql_for("customer_key = ANY(%s)")
    assert any_queries, "expected a WHERE customer_key = ANY(%s) query"
    assert any(
        params and list(params[0]) == ["customer-a"] for _sql, params in any_queries
    )
    # The page query is bounded by LIMIT/OFFSET.
    assert dsql.sql_for("LIMIT %s OFFSET %s")
    # No unfiltered full-table SELECT of the record table ran.
    full_scan = [
        (sql, params)
        for sql, params in dsql.executed
        if "identity_demo_customer_record" in sql
        and "WHERE" not in sql
        and "COUNT" not in sql
    ]
    assert full_scan == []


def test_list_demo_customer_record_paging_headers(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    _seed_demo(dsql)
    with use_caller(ADMIN):
        resp = list_demo_customer_record(
            _request("GET", "/demoCustomerRecord", query_string="limit=1&offset=1")
        )
    assert resp.headers["X-Total-Count"] == "2"
    assert resp.headers["X-Result-Count"] == "1"
    assert len(resp.body) == 1


def test_m2m_sees_all_collection(
    dsql: FakeDSQL, cedar_vp: CedarLikePolicyClient
) -> None:
    _seed_demo(dsql)
    with use_caller(M2M):
        resp = list_demo_customer_record(_request("GET", "/demoCustomerRecord"))
    assert {item["customer"]["id"] for item in resp.body} == {
        "customer-a",
        "customer-b",
    }
