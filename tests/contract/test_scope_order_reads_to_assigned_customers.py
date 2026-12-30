"""Contract tests: policy-decided, fail-closed, customer-scoped order reads.

Task 8.2 of ``scope-order-reads-to-assigned-customers``. Drives both WSGI
harnesses (the real product-ordering and service-ordering routers over the
in-memory DSQL fakes) and asserts, for **all eight** read operations:

- allow → 200 (with paging headers on collections);
- scripted deny → 403 TMF ``Error`` only, no order fields/items/external id/
  customer reference, no ``X-Total-Count``/``X-Result-Count``, correlation id
  echoed;
- ``GALAXY_POLICY_FORCE_FAIL=true`` → 503 ``PolicyServiceUnavailable``;
- item-only outage (``on_call=2``) → 503 with no order data;
- malformed path id → 404 (decomposition: 400, the design's malformed
  ``productOrderId`` mapping) with **zero** policy calls;
- ``pm-empty`` → 200 / 0 / 0;
- ``productOrderId`` unknown and out-of-scope → identical 403 body/status
  without count headers (service-ordering);
- scoped totals, ``state`` totals and paging for both collections.

The harness policy evaluator (``tests/contract/*_wsgi.py``) evaluates the
order-read permits by default, so the allow legs are real decisions; the deny/
outage legs script the fake.

Run (from the repository root)::

    uv run --with schemathesis pytest tests/contract/test_scope_order_reads_to_assigned_customers.py -q
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))

import product_ordering_wsgi as po_wsgi
import service_ordering_wsgi as so_wsgi
from galaxy_common.auth import Caller

PO_BASE = "/tmf-api/productOrderingManagement/v5"
SO_BASE = "/tmf-api/serviceOrderingManagement/v5"

PO_A = "a1b2c3d4-0000-4000-8000-0000000000a1"
PO_B = "b1b2c3d4-0000-4000-8000-0000000000b2"
PO_C1 = "c1b2c3d4-0000-4000-8000-0000000000c1"
PO_ACME = "e1b2c3d4-0000-4000-8000-0000000000e1"
PO_N = "d1b2c3d4-0000-4000-8000-0000000000d4"
UNKNOWN_ID = "7f0c0f0e-0000-4000-8000-000000000000"

CANCEL_PO_A = "ca000000-0000-4000-8000-0000000000a1"
CANCEL_PO_B = "ca000000-0000-4000-8000-0000000000b2"
CANCEL_PO_N = "ca000000-0000-4000-8000-0000000000d4"

SO_A = str(uuid.UUID(int=1))
SO_B = str(uuid.UUID(int=31))
SO_C1 = str(uuid.UUID(int=51))
SO_N = str(uuid.UUID(int=61))
CANCEL_SO_A = "c5000000-0000-4000-8000-0000000000a1"
CANCEL_SO_B = "c5000000-0000-4000-8000-0000000000b2"
CANCEL_SO_N = "c5000000-0000-4000-8000-0000000000d4"

CUSTOMER_A = "customer-a"
CUSTOMER_B = "customer-b"
CUSTOMER_C1 = "cust-1"
CUSTOMER_ACME = "party-acme"

TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)

GALAXY_PM = Caller(kind="user", subject="galaxy-pm", roles=("customerProjectManager",))
PM_B = Caller(kind="user", subject="pm-b", roles=("customerProjectManager",))
PGM_1 = Caller(kind="user", subject="pgm-1", roles=("programManager",))
PM_OPS = Caller(
    kind="user", subject="pm-ops", roles=("customerProjectManager", "orderOperations")
)
PM_EMPTY = Caller(kind="user", subject="pm-empty", roles=("customerProjectManager",))
ADMIN_1 = Caller(kind="user", subject="admin-1", roles=("admin",))
OPS_1 = Caller(kind="user", subject="ops-1", roles=("orderOperations",))
RO_1 = Caller(kind="user", subject="ro-1", roles=("internalReadOnly",))
CAT_1 = Caller(kind="user", subject="cat-1", roles=("catalogManager",))
INT_1 = Caller(kind="user", subject="int-1", roles=("integrationEngineer",))
CLIENT = Caller(kind="client", subject="client-service-ordering-m2m", roles=())

FORBIDDEN_SUBSTRINGS = (
    "customer-a",
    "customer-b",
    "cust-1",
    "party-acme",
    "secret-external-id",
    "secret-order-description",
    "enterprise-secret",
    "secret-cancel-reason",
    "secret-item-id",
    "relatedParty",
    "productOrderItem",
    "serviceOrderItem",
    "externalId",
    "relatedEntity",
    "failureReport",
)

OPS = {
    "po.list": "po",
    "po.item": "po",
    "po.relationships": "po",
    "po.cancellation": "po",
    "so.list": "so",
    "so.item": "so",
    "so.cancellation": "so",
    "so.decomposition": "so",
}
ALL_OPS = list(OPS)
ITEM_OPS = [
    "po.item",
    "po.relationships",
    "po.cancellation",
    "so.item",
    "so.cancellation",
    "so.decomposition",
]


@pytest.fixture(autouse=True)
def _fresh_harnesses() -> Any:
    """Fresh fakes and evaluator per test; the harnesses stay isolated."""
    po_wsgi.reset_harness()
    so_wsgi.reset_harness()
    yield
    po_wsgi.reset_harness()
    so_wsgi.reset_harness()


def _po_call(method: str, path: str, **kwargs: Any) -> Any:
    with po_wsgi.caller_injection():
        return po_wsgi.call(method, path, **kwargs)


def _so_call(method: str, path: str, **kwargs: Any) -> Any:
    with so_wsgi.caller_injection():
        return so_wsgi.call(method, path, **kwargs)


def _as(caller: Caller) -> None:
    po_wsgi.set_caller(caller)
    so_wsgi.set_caller(caller)


def _op_call(op: str, layout: dict[str, Any], **kwargs: Any) -> Any:
    if op == "po.list":
        return _po_call("GET", f"{PO_BASE}/productOrder?offset=0&limit=50", **kwargs)
    if op == "po.item":
        return _po_call("GET", f"{PO_BASE}/productOrder/{layout['po_a']}", **kwargs)
    if op == "po.relationships":
        return _po_call(
            "GET",
            f"{PO_BASE}/productOrder/{layout['po_a']}/productOrderItemRelationship",
            **kwargs,
        )
    if op == "po.cancellation":
        return _po_call(
            "GET", f"{PO_BASE}/cancelProductOrder/{layout['cancel_a']}", **kwargs
        )
    if op == "so.list":
        return _so_call("GET", f"{SO_BASE}/serviceOrder?limit=50", **kwargs)
    if op == "so.item":
        return _so_call("GET", f"{SO_BASE}/serviceOrder/{layout['so_a']}", **kwargs)
    if op == "so.cancellation":
        return _so_call(
            "GET", f"{SO_BASE}/cancelServiceOrder/{layout['cancel_so_a']}", **kwargs
        )
    if op == "so.decomposition":
        return _so_call("GET", f"{SO_BASE}/decomposition/{layout['po_a']}", **kwargs)
    raise AssertionError(f"unknown op {op}")


def _op_path(op: str, layout: dict[str, Any]) -> str:
    if op == "po.item":
        return f"{PO_BASE}/productOrder/{layout['po_a']}"
    if op == "po.relationships":
        return f"{PO_BASE}/productOrder/{layout['po_a']}/productOrderItemRelationship"
    if op == "po.cancellation":
        return f"{PO_BASE}/cancelProductOrder/{layout['cancel_a']}"
    if op == "so.item":
        return f"{SO_BASE}/serviceOrder/{layout['so_a']}"
    if op == "so.cancellation":
        return f"{SO_BASE}/cancelServiceOrder/{layout['cancel_so_a']}"
    if op == "so.decomposition":
        return f"{SO_BASE}/decomposition/{layout['po_a']}"
    return ""


def _seed_layout(op: str) -> dict[str, Any]:
    if OPS[op] == "po":
        return _seed_product_layout(po_wsgi.dsql())
    return _seed_service_layout(so_wsgi.dsql())


def _policy_calls(op: str) -> list[dict[str, Any]]:
    calls = po_wsgi.policy_calls() if OPS[op] == "po" else so_wsgi.policy_calls()
    return list(calls)


def _set_policy(op: str, **kwargs: Any) -> None:
    if OPS[op] == "po":
        po_wsgi.set_policy(**kwargs)
    else:
        so_wsgi.set_policy(**kwargs)


def _audit_rows(op: str) -> list[dict[str, Any]]:
    dsql = po_wsgi.dsql() if OPS[op] == "po" else so_wsgi.dsql()
    return list(dsql.tables.get("identity_audit_entry", []))


def _assert_tmf_error(
    result: Any, status: int, *, reason: str | None = None
) -> dict[str, Any]:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    body = result.body
    assert isinstance(body, dict), f"expected a TMF Error object, got {body!r}"
    assert set(body) <= TMF_ERROR_KEYS, f"non-TMF keys in refusal body: {body}"
    assert body.get("code") == str(status)
    assert body.get("reason"), "TMF Error.reason must be non-empty"
    if reason is not None:
        assert body["reason"] == reason
    assert "x-total-count" not in result.headers, "a refusal carries no count header"
    assert "x-result-count" not in result.headers
    return body


def _assert_no_order_data(
    result: Any, *, extra_forbidden: tuple[str, ...] = ()
) -> None:
    body_text = str(result.body)
    for forbidden in (*FORBIDDEN_SUBSTRINGS, *extra_forbidden):
        assert forbidden not in body_text, (
            f"refusal body leaked order data {forbidden!r}: {result.body!r}"
        )


def _customer_refs(resource: dict[str, Any]) -> set[str]:
    """The customer party ids referenced by a returned order resource."""
    customers: set[str] = set()
    for entry in resource.get("relatedParty") or []:
        if not isinstance(entry, dict) or entry.get("role") != "customer":
            continue
        party = entry.get("partyOrPartyRole")
        if isinstance(party, dict) and party.get("id"):
            customers.add(str(party["id"]))
        elif entry.get("id"):
            customers.add(str(entry["id"]))
    return customers


# ---------------------------------------------------------------------------
# Seeding (the spec volumes: 384 product orders / 100 service orders)
# ---------------------------------------------------------------------------


def _customer_parties(customer_id: str) -> list[dict[str, Any]]:
    return [{"role": "customer", "partyOrPartyRole": {"id": customer_id}}]


def _product_row(
    order_id: str,
    *,
    customer: str | None,
    state: str,
    created_at: str,
    description: str | None = None,
    category: str | None = None,
    external_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"@type": "ProductOrder"}
    if customer is not None:
        payload["relatedParty"] = _customer_parties(customer)
    if external_id is not None:
        payload["externalId"] = [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ]
    return {
        "id": order_id,
        "external_id": external_id,
        "state": state,
        "category": category,
        "description": description,
        "priority": None,
        "requested_start_date": None,
        "requested_completion_date": None,
        "expected_completion_date": None,
        "order_payload": payload,
        "agreement_reference_id": None,
        "agreement_reference_href": None,
        "intake_path": None,
        "contracted_value_validation": None,
        "created_at": created_at,
        "updated_at": created_at,
        "order_classification": None,
        "parent_order_id": None,
        "project_external_id": None,
    }


def _seed_product_item(
    dsql: Any, order_id: str, *, item_key: str, item_id: str
) -> None:
    dsql.seed(
        "product_order_item",
        [
            {
                "id": item_id,
                "order_id": order_id,
                "item_key": item_key,
                "action": "add",
                "quantity": 1,
                "product_specification_id": "6b1c2d3e-0000-4000-8000-000000000001",
                "product_specification_version": "1",
                "item_payload": {"product": {"name": f"item-{item_key}"}},
                "installed_base_entry_id": None,
                "installed_base_inventory_type": None,
                "installed_base_source_system": None,
                "installed_base_read_at": None,
                "created_at": "2026-12-06T18:00:01+00:00",
            }
        ],
    )


def _seed_product_relationships(
    dsql: Any, order_id: str, *, item_ids: tuple[str, str]
) -> None:
    item1, item2 = item_ids
    dsql.seed(
        "product_order_item_relationship",
        [
            {
                "id": "r0000000-0000-4000-8000-000000000001",
                "order_id": order_id,
                "item_id": item1,
                "related_item_id": item2,
                "relationship_type": "bundles",
                "created_at": "2026-12-06T18:00:02+00:00",
            },
            {
                "id": "r0000000-0000-4000-8000-000000000002",
                "order_id": order_id,
                "item_id": item2,
                "related_item_id": item1,
                "relationship_type": "reliesOn",
                "created_at": "2026-12-06T18:00:03+00:00",
            },
        ],
    )


def _seed_product_cancellation(dsql: Any, cancellation_id: str, order_id: str) -> None:
    dsql.seed(
        "product_order_cancellation",
        [
            {
                "id": cancellation_id,
                "order_id": order_id,
                "state": "inProgress",
                "cancellation_reason": "secret-cancel-reason",
                "requested_cancellation_date": None,
                "ponr_report": None,
                "effective_cancellation_date": None,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )


def _seed_product_layout(dsql: Any) -> dict[str, Any]:
    """Seed the spec's 384 product orders, projection, directory and children.

    60 ``customer-a`` (5 inProgress incl. ``po-a``), 27 ``cust-1``, 17
    ``customer-b`` (7 inProgress incl. ``po-b``), 17 ``party-acme`` and 263
    with no customer (9 inProgress incl. ``po-n``).
    """
    base = datetime(2026, 12, 1, tzinfo=UTC)
    groups: list[tuple[str | None, int, int, str, str]] = [
        (CUSTOMER_A, 60, 5, PO_A, "customer_a_ids"),
        (CUSTOMER_C1, 27, 0, PO_C1, "cust1_ids"),
        (CUSTOMER_B, 17, 7, PO_B, "customer_b_ids"),
        (CUSTOMER_ACME, 17, 0, PO_ACME, "acme_ids"),
        (None, 263, 9, PO_N, "no_customer_ids"),
    ]
    layout: dict[str, Any] = {
        "po_a": PO_A,
        "po_b": PO_B,
        "po_c1": PO_C1,
        "po_n": PO_N,
        "cancel_a": CANCEL_PO_A,
        "cancel_b": CANCEL_PO_B,
        "cancel_n": CANCEL_PO_N,
    }
    generated = 100000
    order_index = 0
    all_ids: list[str] = []
    for customer, count, in_progress, named_id, list_key in groups:
        group_ids: list[str] = []
        for offset in range(count):
            if offset == 0:
                order_id = named_id
            else:
                order_id = str(uuid.UUID(int=generated))
                generated += 1
            state = "inProgress" if offset < in_progress else "acknowledged"
            created_at = (base + timedelta(minutes=order_index)).isoformat()
            description = "secret-order-description" if offset == 0 else None
            category = "enterprise-secret" if offset == 0 else None
            external_id = "secret-external-id" if offset == 0 else None
            dsql.seed(
                "product_order",
                [
                    _product_row(
                        order_id,
                        customer=customer,
                        state=state,
                        created_at=created_at,
                        description=description,
                        category=category,
                        external_id=external_id,
                    )
                ],
            )
            if customer is not None:
                dsql.seed(
                    "product_order_customer",
                    [
                        {
                            "product_order_id": order_id,
                            "customer_key": customer,
                            "inherited": False,
                            "created_at": datetime.now(UTC),
                        }
                    ],
                )
            group_ids.append(order_id)
            all_ids.append(order_id)
            order_index += 1
        layout[list_key] = group_ids
    layout["all_ids"] = all_ids

    # Items, relationships and cancellations for the named orders.
    item_ids_a = (
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    )
    item_ids_b = (
        "33333333-3333-4333-8333-333333333333",
        "44444444-4444-4444-8444-444444444444",
    )
    item_ids_n = (
        "55555555-5555-4555-8555-555555555555",
        "66666666-6666-4666-8666-666666666666",
    )
    _seed_product_item(dsql, PO_A, item_key="1", item_id=item_ids_a[0])
    _seed_product_item(dsql, PO_A, item_key="2", item_id=item_ids_a[1])
    _seed_product_item(dsql, PO_B, item_key="1", item_id=item_ids_b[0])
    _seed_product_item(dsql, PO_B, item_key="2", item_id=item_ids_b[1])
    _seed_product_item(dsql, PO_N, item_key="1", item_id=item_ids_n[0])
    _seed_product_item(dsql, PO_N, item_key="2", item_id=item_ids_n[1])
    _seed_product_relationships(dsql, PO_A, item_ids=item_ids_a)
    _seed_product_relationships(dsql, PO_B, item_ids=item_ids_b)
    _seed_product_relationships(dsql, PO_N, item_ids=item_ids_n)
    _seed_product_cancellation(dsql, CANCEL_PO_A, PO_A)
    _seed_product_cancellation(dsql, CANCEL_PO_B, PO_B)
    _seed_product_cancellation(dsql, CANCEL_PO_N, PO_N)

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
    return layout


def _service_row(
    order_id: str,
    *,
    product_order_id: str,
    state: str,
    created_at: str,
    description: str | None = None,
    category: str | None = None,
) -> dict[str, Any]:
    """One service_order row with a deliberately stale relatedParty snapshot.

    The snapshot always says ``customer-a`` (or another value in specific
    tests) while the scope comes from ``product_order_customer``; the service
    read must never use this snapshot.
    """
    return {
        "id": order_id,
        "product_order_id": product_order_id,
        "state": state,
        "category": category,
        "description": description,
        "priority": None,
        "requested_start_date": None,
        "requested_completion_date": None,
        "order_payload": {"relatedParty": _customer_parties(CUSTOMER_A)},
        "created_at": created_at,
        "updated_at": created_at,
    }


def _seed_service_item(dsql: Any, order_id: str, *, item_id: str) -> None:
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


def _seed_service_cancellation(
    dsql: Any, cancellation_id: str, service_order_id: str
) -> None:
    dsql.seed(
        "service_order_cancellation",
        [
            {
                "id": cancellation_id,
                "service_order_id": service_order_id,
                "state": "accepted",
                "cancellation_reason": "secret-cancel-reason",
                "requested_cancellation_date": None,
                "effective_cancellation_date": None,
                "completion_message": None,
                "ponr_report": None,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )


def _seed_decomposition_run(
    dsql: Any, run_id: str, product_order_id: str, service_order_id: str
) -> None:
    dsql.seed(
        "decomposition_run",
        [
            {
                "id": run_id,
                "product_order_id": product_order_id,
                "kind": "create",
                "status": "succeeded",
                "referenced_product_order_id": None,
                "service_order_id": service_order_id,
                "failure_report": None,
                "rule_versions_used": [],
                "correlation_id": "corr-run-1",
                "completed_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )


def _seed_service_layout(dsql: Any) -> dict[str, Any]:
    """Seed the spec's 100 service orders, projection, directory and children.

    30 for ``po-a`` (customer-a, 4 inProgress), 20 for ``po-b`` (customer-b, 6
    inProgress), 10 for ``po-c1`` (cust-1) and 40 for ``po-n`` (no customer, 8
    inProgress).
    """
    base = datetime(2026, 12, 1, tzinfo=UTC)
    groups = [
        (0, 30, PO_A, 4, SO_A, "so_a", "so_a_ids"),
        (30, 50, PO_B, 6, SO_B, "so_b", "so_b_ids"),
        (50, 60, PO_C1, 0, SO_C1, "so_c1", "so_c1_ids"),
        (60, 100, PO_N, 8, SO_N, "so_n", "so_n_ids"),
    ]
    layout: dict[str, Any] = {
        "po_a": PO_A,
        "po_b": PO_B,
        "po_n": PO_N,
        "so_a": SO_A,
        "so_b": SO_B,
        "so_c1": SO_C1,
        "so_n": SO_N,
        "cancel_so_a": CANCEL_SO_A,
        "cancel_so_b": CANCEL_SO_B,
        "cancel_so_n": CANCEL_SO_N,
    }
    for start, end, product_order_id, in_progress, named_id, name, list_key in groups:
        ids: list[str] = []
        for index in range(start, end):
            if index == start:
                order_id = named_id
            else:
                order_id = str(uuid.UUID(int=index + 1))
            state = "inProgress" if index - start < in_progress else "acknowledged"
            timestamp = (base + timedelta(minutes=index)).isoformat()
            description = "secret-order-description" if index == start else None
            category = "enterprise-secret" if index == start else None
            dsql.seed(
                "service_order",
                [
                    _service_row(
                        order_id,
                        product_order_id=product_order_id,
                        state=state,
                        created_at=timestamp,
                        description=description,
                        category=category,
                    )
                ],
            )
            ids.append(order_id)
        layout[list_key] = ids
        layout[name] = ids[0]
    dsql.seed(
        "product_order_customer",
        [
            {
                "product_order_id": PO_A,
                "customer_key": CUSTOMER_A,
                "inherited": False,
                "created_at": datetime.now(UTC),
            },
            {
                "product_order_id": PO_B,
                "customer_key": CUSTOMER_B,
                "inherited": False,
                "created_at": datetime.now(UTC),
            },
            {
                "product_order_id": PO_C1,
                "customer_key": CUSTOMER_C1,
                "inherited": False,
                "created_at": datetime.now(UTC),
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
    _seed_service_item(dsql, SO_A, item_id="77777777-7777-4777-8777-777777777777")
    _seed_service_item(dsql, SO_A, item_id="88888888-8888-4888-8888-888888888888")
    _seed_service_item(dsql, SO_B, item_id="99999999-9999-4999-8999-999999999999")
    _seed_service_cancellation(dsql, CANCEL_SO_A, SO_A)
    _seed_service_cancellation(dsql, CANCEL_SO_B, SO_B)
    _seed_service_cancellation(dsql, CANCEL_SO_N, SO_N)
    _seed_decomposition_run(dsql, "d0000000-0000-4000-8000-0000000000a1", PO_A, SO_A)
    _seed_decomposition_run(dsql, "d0000000-0000-4000-8000-0000000000b2", PO_B, SO_B)
    _seed_decomposition_run(dsql, "d0000000-0000-4000-8000-0000000000d4", PO_N, SO_N)
    return layout


# ---------------------------------------------------------------------------
# 8.1 — harness unit assertions (evaluator semantics, on_call, call counting)
# ---------------------------------------------------------------------------


def test_harness__product_ordering_policy_evaluator_semantics() -> None:
    """The harness evaluator implements the product-order read permits."""
    policy = po_wsgi._ScriptedPolicyClient()
    pm_principal = {"entityType": "User", "entityId": "galaxy-pm"}
    pm_entities = [
        {
            "identifier": pm_principal,
            "attributes": {
                "roles": {"set": [{"string": "customerProjectManager"}]},
                "sub": {"string": "galaxy-pm"},
            },
        }
    ]
    action = {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "readProductOrderData",
    }
    record = {"entityType": "ProductOrder", "entityId": PO_A}
    collection = {"entityType": "ProductOrderCollection", "entityId": "collection"}

    def decide(resource: dict[str, Any], context: dict[str, Any], **kw: Any) -> str:
        return policy.is_authorized(
            policy_store_id="store",
            principal=kw.get("principal", pm_principal),
            action=kw.get("action", action),
            resource=resource,
            context=context,
            entities=kw.get("entities", pm_entities),
        ).decision

    assert decide(collection, {"assignedCustomers": {"set": []}}) == "ALLOW"
    assert (
        decide(
            record, {"assignedCustomers": {"set": []}, "targetCustomers": {"set": []}}
        )
        == "IMPLICIT_DENY"
    )
    assert (
        decide(
            record,
            {
                "assignedCustomers": {"set": [{"string": "customer-a"}]},
                "targetCustomers": {"set": [{"string": "customer-b"}]},
            },
        )
        == "IMPLICIT_DENY"
    )
    assert (
        decide(
            record,
            {
                "assignedCustomers": {"set": [{"string": "customer-a"}]},
                "targetCustomers": {"set": [{"string": "customer-a"}]},
            },
        )
        == "ALLOW"
    )
    # A mixed-role caller (scoped + orderOperations) is unrestricted.
    mixed_entities = [
        {
            "identifier": pm_principal,
            "attributes": {
                "roles": {
                    "set": [
                        {"string": "customerProjectManager"},
                        {"string": "orderOperations"},
                    ]
                },
                "sub": {"string": "galaxy-pm"},
            },
        }
    ]
    assert (
        decide(
            record,
            {"assignedCustomers": {"set": []}, "targetCustomers": {"set": []}},
            entities=mixed_entities,
        )
        == "ALLOW"
    )
    # Client principals are unrestricted.
    client = {"entityType": "Client", "entityId": "client-service-ordering-m2m"}
    assert (
        decide(
            record,
            {"assignedCustomers": {"set": []}, "targetCustomers": {"set": []}},
            principal=client,
            entities=None,
        )
        == "ALLOW"
    )
    assert len(policy.calls) == 6


def test_harness__service_ordering_policy_evaluator_semantics() -> None:
    """The harness evaluator implements the service-order read permits."""
    policy = so_wsgi._ScriptedPolicyClient()
    pm_principal = {"entityType": "User", "entityId": "galaxy-pm"}
    pm_entities = [
        {
            "identifier": pm_principal,
            "attributes": {
                "roles": {"set": [{"string": "customerProjectManager"}]},
                "sub": {"string": "galaxy-pm"},
            },
        }
    ]
    action = {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "readServiceOrderData",
    }
    collection = {"entityType": "ServiceOrderCollection", "entityId": "collection"}
    for resource_type in ("ServiceOrder", "ServiceOrderDecomposition"):
        resource = {"entityType": resource_type, "entityId": "x"}
        empty = policy.is_authorized(
            policy_store_id="store",
            principal=pm_principal,
            action=action,
            resource=resource,
            context={"assignedCustomers": {"set": []}, "targetCustomers": {"set": []}},
            entities=pm_entities,
        )
        assert empty.decision == "IMPLICIT_DENY"
        allowed = policy.is_authorized(
            policy_store_id="store",
            principal=pm_principal,
            action=action,
            resource=resource,
            context={
                "assignedCustomers": {"set": [{"string": "customer-a"}]},
                "targetCustomers": {"set": [{"string": "customer-a"}]},
            },
            entities=pm_entities,
        )
        assert allowed.decision == "ALLOW"
    gate = policy.is_authorized(
        policy_store_id="store",
        principal=pm_principal,
        action=action,
        resource=collection,
        context={"assignedCustomers": {"set": []}},
        entities=pm_entities,
    )
    assert gate.decision == "ALLOW"
    assert len(policy.calls) == 5


@pytest.mark.parametrize("op", ["po.item", "so.item"])
def test_harness__on_call_2_raises_only_on_the_item_decision(op: str) -> None:
    """``set_policy(raises=..., on_call=2)`` fails only the 2nd policy call."""
    layout = _seed_layout(op)
    _as(GALAXY_PM)
    _set_policy(op, raises=RuntimeError("VP timeout"), on_call=2)
    result = _op_call(op, layout)
    assert result.status == 503, result.body
    assert len(_policy_calls(op)) == 2
    # The gate call (1) carried the collection resource; the item call (2)
    # carried the record resource.
    calls = _policy_calls(op)
    assert calls[0]["resource"]["entityType"].endswith("Collection")
    expected = layout["po_a"] if op == "po.item" else layout["so_a"]
    assert calls[1]["resource"]["entityId"] == expected
    assert result.body["reason"] == "PolicyServiceUnavailable"


# ---------------------------------------------------------------------------
# Per-operation allow / deny / outage / malformed path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op", ALL_OPS)
def test_scope_read_operation__allow_returns_200(op: str) -> None:
    """Each of the eight read operations allows the assigned PM (200)."""
    layout = _seed_layout(op)
    _as(GALAXY_PM)
    result = _op_call(op, layout)
    assert result.status == 200, (
        f"{op} expected 200, got {result.status}: {result.body}"
    )
    calls = _policy_calls(op)
    if op.endswith(".list"):
        assert len(calls) == 1
        assert calls[0]["resource"]["entityType"].endswith("Collection")
        assert "targetCustomers" not in calls[0]["context"]
        assert isinstance(result.body, list)
        assert result.headers.get("x-total-count") is not None
        assert result.headers.get("x-result-count") is not None
    else:
        assert len(calls) == 2
        assert calls[0]["resource"]["entityType"].endswith("Collection")
        assert calls[1]["context"]["targetCustomers"] == {
            "set": [{"string": "customer-a"}]
        }
        assert calls[1]["context"]["assignedCustomers"] == {
            "set": [{"string": "customer-a"}]
        }
    if op == "po.item":
        assert result.body["id"] == layout["po_a"]
        assert len(result.body.get("productOrderItem") or []) == 2
    elif op == "po.relationships":
        assert len(result.body) == 2
        assert result.headers["x-total-count"] == "2"
        assert result.headers["x-result-count"] == "2"
    elif op == "po.cancellation":
        assert result.body["id"] == layout["cancel_a"]
    elif op == "so.item":
        assert result.body["id"] == layout["so_a"]
        assert len(result.body.get("serviceOrderItem") or []) == 2
    elif op == "so.cancellation":
        assert result.body["id"] == layout["cancel_so_a"]
    elif op == "so.decomposition":
        assert result.body["productOrderId"] == layout["po_a"]
        assert result.body["status"] == "succeeded"


@pytest.mark.parametrize("op", ALL_OPS)
def test_scope_read_operation__scripted_deny_returns_403_tmf_error_no_data(
    op: str,
) -> None:
    """A scripted policy deny gives 403, TMF Error only, no data or counts."""
    layout = _seed_layout(op)
    _as(GALAXY_PM)
    _set_policy(op, decision="EXPLICIT_DENY")
    correlation = f"corr-deny-{op}"
    result = _op_call(op, layout, headers={"X-Correlation-Id": correlation})
    body = _assert_tmf_error(result, 403)
    _assert_no_order_data(result)
    assert result.headers.get("x-correlation-id") == correlation
    assert len(_policy_calls(op)) == 1, "the gate deny stops before any item call"
    # The denial is audited with the request correlation id.
    rows = _audit_rows(op)
    assert len(rows) == 1
    assert rows[0]["action"] == "request.denied"
    assert rows[0]["outcome"] == "denied"
    assert rows[0]["actor"] == "galaxy-pm"
    assert rows[0]["correlation_id"] == correlation
    assert body["status"] == "403"


@pytest.mark.parametrize("op", ALL_OPS)
def test_scope_read_operation__force_fail_returns_503_policy_unavailable(
    op: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GALAXY_POLICY_FORCE_FAIL=true`` fails every read closed with 503."""
    layout = _seed_layout(op)
    _as(GALAXY_PM)
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")
    correlation = f"corr-force-{op}"
    result = _op_call(op, layout, headers={"X-Correlation-Id": correlation})
    body = _assert_tmf_error(result, 503, reason="PolicyServiceUnavailable")
    _assert_no_order_data(result)
    assert result.headers.get("x-correlation-id") == correlation
    # The force-fail toggle short-circuits before the VP client call.
    assert _policy_calls(op) == []
    assert _audit_rows(op)[0]["action"] == "request.unavailable"
    assert _audit_rows(op)[0]["correlation_id"] == correlation
    assert body["status"] == "503"


@pytest.mark.parametrize("op", ITEM_OPS)
def test_scope_read_operation__item_decision_outage_returns_503_no_data(
    op: str,
) -> None:
    """An item-decision outage (``on_call=2``) returns 503 and discards rows."""
    layout = _seed_layout(op)
    _as(GALAXY_PM)
    _set_policy(op, raises=RuntimeError("VP timeout"), on_call=2)
    correlation = f"corr-item-outage-{op}"
    result = _op_call(op, layout, headers={"X-Correlation-Id": correlation})
    body = _assert_tmf_error(result, 503, reason="PolicyServiceUnavailable")
    _assert_no_order_data(result)
    assert result.headers.get("x-correlation-id") == correlation
    calls = _policy_calls(op)
    assert len(calls) == 2
    assert calls[0]["resource"]["entityType"].endswith("Collection")
    if op in ("po.item", "po.relationships", "po.cancellation"):
        expected_entity = layout["po_a"]
    elif op in ("so.item", "so.cancellation"):
        expected_entity = layout["so_a"]
    else:
        expected_entity = layout["po_a"]
    assert calls[1]["resource"]["entityId"] == expected_entity
    rows = _audit_rows(op)
    assert len(rows) == 1
    assert rows[0]["action"] == "request.unavailable"
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["correlation_id"] == correlation
    assert body["status"] == "503"


_MALFORMED_CASES = [
    pytest.param("po.item", f"{PO_BASE}/productOrder/not-a-uuid", 404, id="po-item"),
    pytest.param(
        "po.relationships",
        f"{PO_BASE}/productOrder/not-a-uuid/productOrderItemRelationship",
        404,
        id="po-relationships",
    ),
    pytest.param(
        "po.cancellation",
        f"{PO_BASE}/cancelProductOrder/not-a-uuid",
        404,
        id="po-cancellation",
    ),
    pytest.param("so.item", f"{SO_BASE}/serviceOrder/not-a-uuid", 404, id="so-item"),
    pytest.param(
        "so.cancellation",
        f"{SO_BASE}/cancelServiceOrder/not-a-uuid",
        404,
        id="so-cancellation",
    ),
    pytest.param(
        "so.decomposition",
        f"{SO_BASE}/decomposition/not-a-uuid",
        400,
        id="so-decomposition",
    ),
]


@pytest.mark.parametrize(("op", "path", "expected_status"), _MALFORMED_CASES)
def test_scope_read_operation__malformed_path_id_zero_policy_calls(
    op: str, path: str, expected_status: int
) -> None:
    """A malformed path id is rejected before any policy call or SQL."""
    _as(GALAXY_PM)
    result = (
        _po_call("GET", path, headers={"X-Correlation-Id": "corr-malformed"})
        if OPS[op] == "po"
        else _so_call("GET", path, headers={"X-Correlation-Id": "corr-malformed"})
    )
    body = _assert_tmf_error(result, expected_status)
    assert _policy_calls(op) == [], "no policy decision is made for a malformed id"
    assert result.headers.get("x-correlation-id") == "corr-malformed"
    # Decomposition's productOrderId is a 400 InvalidInput (design › Error
    # model); every other malformed path id is a 404 NotFound.
    if expected_status == 400:
        assert body["reason"] == "InvalidInput"
    assert "x-total-count" not in result.headers


def test_scope_order_reads__pm_empty_collections_200_zero_zero() -> None:
    """``pm-empty`` (no assignments) reads both collections as 200/0/0."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(PM_EMPTY)
    product = _po_call("GET", f"{PO_BASE}/productOrder?limit=50")
    assert product.status == 200
    assert product.body == []
    assert product.headers["x-total-count"] == "0"
    assert product.headers["x-result-count"] == "0"
    service = _so_call("GET", f"{SO_BASE}/serviceOrder?limit=50")
    assert service.status == 200
    assert service.body == []
    assert service.headers["x-total-count"] == "0"
    assert service.headers["x-result-count"] == "0"
    # One gate decision per empty collection; no count/page or projection SQL.
    assert len(po_wsgi.policy_calls()) == 1
    assert len(so_wsgi.policy_calls()) == 1
    assert so_wsgi.dsql().sql_for("FROM service_order") == []
    assert so_wsgi.dsql().sql_for("FROM product_order_customer") == []


def test_service_ordering__product_order_filter_refusal_is_identical_for_unknown_and_out_of_scope() -> (
    None
):
    """Unknown and out-of-scope ``productOrderId`` filters give the same 403."""
    layout = _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    out_of_scope = _so_call(
        "GET",
        f"{SO_BASE}/serviceOrder?productOrderId={layout['po_b']}",
        headers={"X-Correlation-Id": "corr-filter-b"},
    )
    unknown = _so_call(
        "GET",
        f"{SO_BASE}/serviceOrder?productOrderId={UNKNOWN_ID}",
        headers={"X-Correlation-Id": "corr-filter-unknown"},
    )
    no_customer = _so_call(
        "GET",
        f"{SO_BASE}/serviceOrder?productOrderId={PO_N}",
        headers={"X-Correlation-Id": "corr-filter-n"},
    )
    body_b = _assert_tmf_error(out_of_scope, 403)
    body_unknown = _assert_tmf_error(unknown, 403)
    body_n = _assert_tmf_error(no_customer, 403)
    assert body_b == body_unknown, "unknown and out-of-scope must be indistinguishable"
    assert body_b == body_n, "a no-customer product order is refused identically"
    assert out_of_scope.headers.get("x-correlation-id") == "corr-filter-b"
    assert unknown.headers.get("x-correlation-id") == "corr-filter-unknown"
    for result in (out_of_scope, unknown, no_customer):
        _assert_no_order_data(result)
        assert "x-total-count" not in result.headers
        assert "x-result-count" not in result.headers
    # Each refusal wrote a request.denied audit row on the collection target.
    rows = so_wsgi.dsql().tables.get("identity_audit_entry", [])
    assert len(rows) == 3
    assert all(r["action"] == "request.denied" for r in rows)
    assert all(r["target"] == "ServiceOrderCollection" for r in rows)
    assert {r["correlation_id"] for r in rows} == {
        "corr-filter-b",
        "corr-filter-unknown",
        "corr-filter-n",
    }
    assert so_wsgi.dsql().sql_for("FROM service_order") == []

    # In-scope filter: the page is scoped and counted.
    in_scope = _so_call(
        "GET", f"{SO_BASE}/serviceOrder?productOrderId={layout['po_a']}"
    )
    assert in_scope.status == 200
    assert in_scope.headers["x-total-count"] == "30"
    assert in_scope.headers["x-result-count"] == "30"
    assert len(in_scope.body) == 30
    assert all(
        item["relatedEntity"][0]["id"] == layout["po_a"] for item in in_scope.body
    )

    # Unrestricted callers keep their unchanged empty-page behaviour.
    _as(OPS_1)
    unrestricted = _so_call(
        "GET", f"{SO_BASE}/serviceOrder?productOrderId={UNKNOWN_ID}"
    )
    assert unrestricted.status == 200
    assert unrestricted.body == []
    assert unrestricted.headers["x-total-count"] == "0"
    assert unrestricted.headers["x-result-count"] == "0"


def test_scope_order_reads__product_scoped_totals_state_and_paging() -> None:
    """Product collection scoped totals, state totals and paging (spec)."""
    layout = _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    first = _po_call("GET", f"{PO_BASE}/productOrder?offset=0&limit=50")
    assert first.status == 200
    assert len(first.body) == 50
    assert first.headers["x-total-count"] == "60"
    assert first.headers["x-result-count"] == "50"
    returned_ids = {item["id"] for item in first.body}
    assert returned_ids <= set(layout["customer_a_ids"])
    assert not (returned_ids & set(layout["customer_b_ids"]))
    assert not (returned_ids & set(layout["no_customer_ids"]))
    assert all(_customer_refs(item) == {CUSTOMER_A} for item in first.body)

    second = _po_call("GET", f"{PO_BASE}/productOrder?offset=50&limit=50")
    assert second.status == 200
    assert len(second.body) == 10
    assert second.headers["x-total-count"] == "60"
    assert second.headers["x-result-count"] == "10"
    assert {item["id"] for item in second.body} <= set(layout["customer_a_ids"])
    assert not ({item["id"] for item in second.body} & returned_ids)

    in_progress = _po_call("GET", f"{PO_BASE}/productOrder?state=inProgress")
    assert in_progress.status == 200
    assert len(in_progress.body) == 5
    assert in_progress.headers["x-total-count"] == "5"
    assert in_progress.headers["x-result-count"] == "5"
    assert all(item["state"] == "inProgress" for item in in_progress.body)
    assert all(_customer_refs(item) == {CUSTOMER_A} for item in in_progress.body)


def test_scope_order_reads__service_scoped_totals_state_and_paging() -> None:
    """Service collection scoped totals, state totals and paging (spec)."""
    layout = _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    first = _so_call("GET", f"{SO_BASE}/serviceOrder?offset=0&limit=50")
    assert first.status == 200
    assert len(first.body) == 30
    assert first.headers["x-total-count"] == "30"
    assert first.headers["x-result-count"] == "30"
    returned_ids = {item["id"] for item in first.body}
    assert returned_ids <= set(layout["so_a_ids"])
    assert not (returned_ids & set(layout["so_b_ids"]))
    assert not (returned_ids & set(layout["so_n_ids"]))
    assert not (returned_ids & set(layout["so_c1_ids"]))

    second = _so_call("GET", f"{SO_BASE}/serviceOrder?offset=20&limit=10")
    assert second.status == 200
    assert len(second.body) == 10
    assert second.headers["x-total-count"] == "30"
    assert second.headers["x-result-count"] == "10"
    assert {item["id"] for item in second.body} <= set(layout["so_a_ids"])

    in_progress = _so_call("GET", f"{SO_BASE}/serviceOrder?state=inProgress")
    assert in_progress.status == 200
    assert len(in_progress.body) == 4
    assert in_progress.headers["x-total-count"] == "4"
    assert in_progress.headers["x-result-count"] == "4"
    assert all(item["state"] == "inProgress" for item in in_progress.body)
    assert {item["id"] for item in in_progress.body} <= set(layout["so_a_ids"])


def test_scope_order_reads__role_matrix_totals() -> None:
    """The role matrix over both collections (spec roles and mixed precedence)."""
    po_wsgi.dsql()  # ensure the fakedb is installed before seeding
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    matrix = [
        (GALAXY_PM, 60, 30),
        (PM_B, 17, 20),
        (PGM_1, 77, 50),
        (PM_OPS, 384, 100),
        (PM_EMPTY, 0, 0),
        (ADMIN_1, 384, 100),
        (OPS_1, 384, 100),
        (RO_1, 384, 100),
        (CAT_1, 384, 100),
        (INT_1, 384, 100),
        (CLIENT, 384, 100),
    ]
    for caller, product_total, service_total in matrix:
        _as(caller)
        product = _po_call("GET", f"{PO_BASE}/productOrder?limit=1")
        service = _so_call("GET", f"{SO_BASE}/serviceOrder?limit=1")
        assert product.status == 200
        assert service.status == 200
        assert product.headers["x-total-count"] == str(product_total), caller.subject
        assert service.headers["x-total-count"] == str(service_total), caller.subject
