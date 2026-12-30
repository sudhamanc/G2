"""Security suite: scope-order-reads-to-assigned-customers (task 8.3).

Covers every scenario in the three spec deltas through the real routers and
the WSGI harnesses (the harness policy evaluator mirrors the five Cedar
order-read permits; the in-memory DSQL fakes hold the order store, the
``product_order_customer`` projection and the identity directory):

- product-ordering specs/product-ordering/spec.md;
- service-ordering specs/service-ordering/spec.md;
- identity-access specs/identity-access/spec.md.

Also pins TM-01..TM-04 from factory/threat-model.md, refusal integrity and
refusal logs, TM-02 the failure/refusal matrix, 503 injection per handler
group, the role matrix and mixed-role precedence.

Run (from the repository root)::

    uv run pytest tests/security/test_scope_order_reads_to_assigned_customers.py -q
"""

from __future__ import annotations

import contextlib
import logging
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import product_ordering_wsgi as po_wsgi
import service_ordering_wsgi as so_wsgi
from galaxy_common.auth import Caller
from galaxy_common.observability import CorrelationFilter

PO_BASE = "/tmf-api/productOrderingManagement/v5"
SO_BASE = "/tmf-api/serviceOrderingManagement/v5"
PO_COLLECTION = f"{PO_BASE}/productOrder"
PO_CANCEL = f"{PO_BASE}/cancelProductOrder"
SO_COLLECTION = f"{SO_BASE}/serviceOrder"
SO_CANCEL = f"{SO_BASE}/cancelServiceOrder"
SO_DECOMPOSITION = f"{SO_BASE}/decomposition"
PO_AUDIT = f"{PO_BASE}/auditRecord"

PO_A = "a1b2c3d4-0000-4000-8000-0000000000a1"
PO_B = "b1b2c3d4-0000-4000-8000-0000000000b2"
PO_C1 = "c1b2c3d4-0000-4000-8000-0000000000c1"
PO_ACME = "e1b2c3d4-0000-4000-8000-0000000000e1"
PO_N = "d1b2c3d4-0000-4000-8000-0000000000d4"
UNKNOWN_ID = "7f0c0f0e-0000-4000-8000-000000000000"

PO_T = "b1111111-1111-4111-8111-111111111111"
PO_R = "b2222222-2222-4222-8222-222222222222"
PO_RN = "b3333333-3333-4333-8333-333333333333"
PO_R2 = "b4444444-4444-4444-8444-444444444444"
PO_U = "a1111111-1111-4111-8111-111111111111"
PO_C = "a2222222-2222-4222-8222-222222222222"
PO_U2 = "a3333333-3333-4333-8333-333333333333"
PO_CHILD_A = "a4444444-4444-4444-8444-444444444444"
PO_CHILD_B = "a5555555-5555-4555-8555-555555555555"

CANCEL_PO_A = "ca000000-0000-4000-8000-0000000000a1"
CANCEL_PO_B = "ca000000-0000-4000-8000-0000000000b2"
CANCEL_PO_N = "ca000000-0000-4000-8000-0000000000d4"

SO_A = str(uuid.UUID(int=1))
SO_B = str(uuid.UUID(int=31))
SO_C1 = str(uuid.UUID(int=51))
SO_N = str(uuid.UUID(int=61))
SO_CHILD_A = "c0000000-0000-4000-8000-0000000000a4"
SO_CHILD_B = "c0000000-0000-4000-8000-0000000000b5"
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

ORDER_OPERATIONS_CALLER = Caller(
    kind="user", subject="ops-contract-sub", roles=("orderOperations",)
)
CPQ_M2M_CALLER = Caller(kind="client", subject="client-cpq-simulator-m2m", roles=())
SERVICE_M2M_CALLER = Caller(
    kind="client", subject="client-service-ordering-m2m", roles=()
)

#: The TMF Error body keys (refusal-integrity assertion).
_ORDER_STORE_PRODUCT_TABLES = (
    "product_order",
    "product_order_item",
    "product_order_item_relationship",
    "product_order_customer",
    "product_order_cancellation",
    "product_order_revision",
)
_ORDER_STORE_SERVICE_FRAGMENTS = (
    "FROM service_order",
    "FROM service_order_item",
    "FROM service_order_cancellation",
    "FROM decomposition_run",
    "FROM service_order_revision",
    "FROM product_order_customer",
)
_STANDARD_RECORD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__)

PRODUCT_OPS = ["po.list", "po.item", "po.relationships", "po.cancellation"]
SERVICE_OPS = ["so.list", "so.item", "so.cancellation", "so.decomposition"]
ALL_OPS = PRODUCT_OPS + SERVICE_OPS
ITEM_OPS = [
    "po.item",
    "po.relationships",
    "po.cancellation",
    "so.item",
    "so.cancellation",
    "so.decomposition",
]
OP_COMPONENT = {op: ("po" if op.startswith("po.") else "so") for op in ALL_OPS}


# ---------------------------------------------------------------------------
# Fixtures and call helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_tables() -> Any:
    """Moto-backed idempotency tables for both components (commands use them).

    Each harness has its own table name; the wrappers set the matching
    ``IDEMPOTENCY_TABLE_NAME`` around every call so the cached persistence
    layers stay isolated.
    """
    import boto3
    from moto import mock_aws

    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-2")
        for name in (po_wsgi.IDEMPOTENCY_TABLE, so_wsgi.IDEMPOTENCY_TABLE):
            client.create_table(
                TableName=name,
                KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
        yield


@pytest.fixture(autouse=True)
def _fresh_harnesses() -> Any:
    po_wsgi.reset_harness()
    so_wsgi.reset_harness()
    yield
    po_wsgi.reset_harness()
    so_wsgi.reset_harness()


def _po_call(method: str, path: str, **kwargs: Any) -> Any:
    with po_wsgi.idempotency_table_env(), po_wsgi.caller_injection():
        return po_wsgi.call(method, path, **kwargs)


def _so_call(method: str, path: str, **kwargs: Any) -> Any:
    with so_wsgi.idempotency_table_env(), so_wsgi.caller_injection():
        return so_wsgi.call(method, path, **kwargs)


def _as(caller: Caller) -> None:
    po_wsgi.set_caller(caller)
    so_wsgi.set_caller(caller)


def _set_policy(component: str, **kwargs: Any) -> None:
    if component == "po":
        po_wsgi.set_policy(**kwargs)
    else:
        so_wsgi.set_policy(**kwargs)


def _policy_calls(component: str) -> list[dict[str, Any]]:
    calls = po_wsgi.policy_calls() if component == "po" else so_wsgi.policy_calls()
    return list(calls)


def _audit_rows(component: str) -> list[dict[str, Any]]:
    dsql = po_wsgi.dsql() if component == "po" else so_wsgi.dsql()
    return list(dsql.tables.get("identity_audit_entry", []))


def _op_call(op: str, layout: dict[str, Any], **kwargs: Any) -> Any:
    if op == "po.list":
        return _po_call("GET", f"{PO_COLLECTION}?offset=0&limit=50", **kwargs)
    if op == "po.item":
        return _po_call("GET", f"{PO_COLLECTION}/{layout['po_a']}", **kwargs)
    if op == "po.relationships":
        return _po_call(
            "GET",
            f"{PO_COLLECTION}/{layout['po_a']}/productOrderItemRelationship",
            **kwargs,
        )
    if op == "po.cancellation":
        return _po_call("GET", f"{PO_CANCEL}/{layout['cancel_a']}", **kwargs)
    if op == "so.list":
        return _so_call("GET", f"{SO_COLLECTION}?limit=50", **kwargs)
    if op == "so.item":
        return _so_call("GET", f"{SO_COLLECTION}/{layout['so_a']}", **kwargs)
    if op == "so.cancellation":
        return _so_call("GET", f"{SO_CANCEL}/{layout['cancel_so_a']}", **kwargs)
    if op == "so.decomposition":
        return _so_call("GET", f"{SO_DECOMPOSITION}/{layout['po_a']}", **kwargs)
    raise AssertionError(f"unknown op {op}")


def _seed_layout(op: str) -> dict[str, Any]:
    if OP_COMPONENT[op] == "po":
        return _seed_product_layout(po_wsgi.dsql())
    return _seed_service_layout(so_wsgi.dsql())


def _assert_error(
    result: Any,
    status: int,
    *,
    reason: str | None = None,
    status_field: bool = True,
) -> dict[str, Any]:
    """A refusal is a TMF ``Error`` body only, with no count headers."""
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body!r}"
    )
    body = result.body
    assert isinstance(body, dict)
    assert set(body) <= TMF_ERROR_KEYS, f"non-TMF keys in refusal body: {body!r}"
    assert body.get("code") == str(status)
    assert body.get("reason"), "TMF Error.reason must be non-empty"
    if reason is not None:
        assert body["reason"] == reason
    if status_field:
        assert body.get("status") == str(status)
    assert "x-total-count" not in result.headers, "a refusal carries no count header"
    assert "x-result-count" not in result.headers
    assert result.headers.get("x-correlation-id")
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


def _secrets() -> tuple[str, ...]:
    return (
        CUSTOMER_A,
        CUSTOMER_B,
        CUSTOMER_C1,
        CUSTOMER_ACME,
        "secret-order-description",
        "enterprise-secret",
        "secret-external-id",
        "secret-item-id",
        "secret-cancel-reason",
        "secret-failure-reason",
        "relatedParty",
        "productOrderItem",
        "serviceOrderItem",
        "externalId",
    )


def _assert_no_leak(result: Any, extra: tuple[str, ...] = ()) -> None:
    text = str(result.body)
    for secret in (*_secrets(), *extra):
        if not secret:
            continue
        assert secret not in text, f"refusal body leaked {secret!r}: {result.body!r}"


def _custom_log_attrs(record: logging.LogRecord) -> dict[str, Any]:
    excluded = _STANDARD_RECORD_ATTRS | {"message"}
    return {key: value for key, value in record.__dict__.items() if key not in excluded}


def _record_text(record: logging.LogRecord) -> str:
    pieces = [record.getMessage()]
    for key, value in _custom_log_attrs(record).items():
        pieces.append(f"{key}={value}")
    if record.exc_text:
        pieces.append(record.exc_text)
    return " ".join(pieces)


@contextlib.contextmanager
def _correlation_filter(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    correlation_filter = CorrelationFilter()
    caplog.handler.addFilter(correlation_filter)
    try:
        yield
    finally:
        caplog.handler.removeFilter(correlation_filter)


def _product_order_sql(dsql: Any) -> list[tuple[str, tuple[Any, ...] | None]]:
    entries: list[tuple[str, tuple[Any, ...] | None]] = []
    for sql, params in dsql.executed:
        for table in _ORDER_STORE_PRODUCT_TABLES:
            if (
                f"FROM {table}" in sql
                or f"INTO {table}" in sql
                or f"UPDATE {table}" in sql
            ):
                entries.append((sql, params))
                break
    return entries


def _service_order_sql(dsql: Any) -> list[tuple[str, tuple[Any, ...] | None]]:
    return [
        (sql, params)
        for sql, params in dsql.executed
        if any(fragment in sql for fragment in _ORDER_STORE_SERVICE_FRAGMENTS)
    ]


def _customer_refs(resource: dict[str, Any]) -> set[str]:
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


def _customer_parties(customer_id: str) -> list[dict[str, Any]]:
    return [{"role": "customer", "partyOrPartyRole": {"id": customer_id}}]


def _context_has_empty_string(value: Any) -> bool:
    """True when any nested Cedar string value is the empty string."""
    if isinstance(value, dict):
        string = value.get("string")
        if isinstance(string, str) and string == "":
            return True
        for nested in value.values():
            if _context_has_empty_string(nested):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_context_has_empty_string(item) for item in value)
    return False


# ---------------------------------------------------------------------------
# Seeding helpers
# ---------------------------------------------------------------------------


def _seed_product_order(
    dsql: Any,
    order_id: str,
    *,
    customer: str | None = None,
    related_party: list[dict[str, Any]] | None = None,
    state: str = "acknowledged",
    created_at: str = "2026-12-06T18:00:00+00:00",
    projection: list[tuple[str, bool]] | None = None,
    description: str | None = None,
    category: str | None = None,
    external_id: str | None = None,
    classification: str | None = None,
    parent_order_id: str | None = None,
    project_external_id: str | None = None,
) -> None:
    payload: dict[str, Any] = {"@type": "ProductOrder"}
    if related_party is not None:
        payload["relatedParty"] = related_party
    elif customer is not None:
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
    row: dict[str, Any] = {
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
        "order_classification": classification,
        "parent_order_id": parent_order_id,
        "project_external_id": project_external_id,
    }
    dsql.seed("product_order", [row])
    keys = (
        projection
        if projection is not None
        else ([(customer, False)] if customer is not None else [])
    )
    for customer_key, inherited in keys:
        dsql.seed(
            "product_order_customer",
            [
                {
                    "product_order_id": order_id,
                    "customer_key": customer_key,
                    "inherited": inherited,
                    "created_at": datetime.now(UTC),
                }
            ],
        )


def _seed_revision_link(dsql: Any, original: str, revision: str) -> None:
    dsql.seed(
        "product_order_revision",
        [
            {
                "original_order_id": original,
                "revision_order_id": revision,
                "created_at": "2026-12-06T18:00:01+00:00",
            }
        ],
    )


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


def _seed_product_relationship(
    dsql: Any,
    order_id: str,
    *,
    relationship_id: str,
    item_id: str,
    related_item_id: str,
    relationship_type: str = "bundles",
    created_at: str = "2026-12-06T18:00:02+00:00",
) -> None:
    dsql.seed(
        "product_order_item_relationship",
        [
            {
                "id": relationship_id,
                "order_id": order_id,
                "item_id": item_id,
                "related_item_id": related_item_id,
                "relationship_type": relationship_type,
                "created_at": created_at,
            }
        ],
    )


def _seed_product_cancellation(
    dsql: Any,
    cancellation_id: str,
    order_id: str,
    *,
    reason: str = "secret-cancel-reason",
) -> None:
    dsql.seed(
        "product_order_cancellation",
        [
            {
                "id": cancellation_id,
                "order_id": order_id,
                "state": "inProgress",
                "cancellation_reason": reason,
                "requested_cancellation_date": None,
                "ponr_report": None,
                "effective_cancellation_date": None,
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )


def _seed_directory(dsql: Any) -> None:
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


def _seed_product_layout(dsql: Any) -> dict[str, Any]:
    """The spec's 384 product orders + projection + directory + children."""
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
            _seed_product_order(
                dsql,
                order_id,
                customer=customer,
                state=state,
                created_at=created_at,
                description=("secret-order-description" if offset == 0 else None),
                category="enterprise-secret" if offset == 0 else None,
                external_id="secret-external-id" if offset == 0 else None,
            )
            group_ids.append(order_id)
            all_ids.append(order_id)
            order_index += 1
        layout[list_key] = group_ids
    layout["all_ids"] = all_ids

    item_a = (
        "11111111-1111-4111-8111-111111111111",
        "22222222-2222-4222-8222-222222222222",
    )
    item_b = (
        "33333333-3333-4333-8333-333333333333",
        "44444444-4444-4444-8444-444444444444",
    )
    item_n = (
        "55555555-5555-4555-8555-555555555555",
        "66666666-6666-4666-8666-666666666666",
    )
    for order_id, items in ((PO_A, item_a), (PO_B, item_b), (PO_N, item_n)):
        _seed_product_item(dsql, order_id, item_key="1", item_id=items[0])
        _seed_product_item(dsql, order_id, item_key="2", item_id=items[1])
        _seed_product_relationship(
            dsql,
            order_id,
            relationship_id="r0000000-0000-4000-8000-000000000001",
            item_id=items[0],
            related_item_id=items[1],
        )
        _seed_product_relationship(
            dsql,
            order_id,
            relationship_id="r0000000-0000-4000-8000-000000000002",
            item_id=items[1],
            related_item_id=items[0],
            relationship_type="reliesOn",
            created_at="2026-12-06T18:00:03+00:00",
        )
    _seed_product_cancellation(dsql, CANCEL_PO_A, PO_A)
    _seed_product_cancellation(dsql, CANCEL_PO_B, PO_B)
    _seed_product_cancellation(dsql, CANCEL_PO_N, PO_N)
    _seed_directory(dsql)
    return layout


def _seed_service_order(
    dsql: Any,
    order_id: str,
    *,
    product_order_id: str,
    state: str = "acknowledged",
    created_at: str = "2026-12-06T18:00:00+00:00",
    description: str | None = None,
    category: str | None = None,
) -> None:
    dsql.seed(
        "service_order",
        [
            {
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
        ],
    )


def _seed_service_projection(dsql: Any, product_order_id: str, keys: list[str]) -> None:
    dsql.seed(
        "product_order_customer",
        [
            {
                "product_order_id": product_order_id,
                "customer_key": key,
                "inherited": False,
                "created_at": datetime.now(UTC),
            }
            for key in keys
        ],
    )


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
    dsql: Any,
    cancellation_id: str,
    service_order_id: str,
    *,
    reason: str = "secret-cancel-reason",
) -> None:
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


def _seed_decomposition_run(
    dsql: Any,
    run_id: str,
    product_order_id: str,
    *,
    status: str = "succeeded",
    service_order_id: str | None = None,
    failure_report: dict[str, Any] | None = None,
) -> None:
    dsql.seed(
        "decomposition_run",
        [
            {
                "id": run_id,
                "product_order_id": product_order_id,
                "kind": "create",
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


def _seed_service_layout(dsql: Any) -> dict[str, Any]:
    """The spec's 100 service orders + projection + directory + children."""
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
            order_id = named_id if index == start else str(uuid.UUID(int=index + 1))
            state = "inProgress" if index - start < in_progress else "acknowledged"
            timestamp = (base + timedelta(minutes=index)).isoformat()
            _seed_service_order(
                dsql,
                order_id,
                product_order_id=product_order_id,
                state=state,
                created_at=timestamp,
                description=("secret-order-description" if index == start else None),
                category="enterprise-secret" if index == start else None,
            )
            ids.append(order_id)
        layout[list_key] = ids
        layout[name] = ids[0]
    _seed_service_projection(dsql, PO_A, [CUSTOMER_A])
    _seed_service_projection(dsql, PO_B, [CUSTOMER_B])
    _seed_service_projection(dsql, PO_C1, [CUSTOMER_C1])
    _seed_directory(dsql)
    _seed_service_item(dsql, SO_A, item_id="77777777-7777-4777-8777-777777777777")
    _seed_service_item(dsql, SO_A, item_id="88888888-8888-4888-8888-888888888888")
    _seed_service_item(dsql, SO_B, item_id="99999999-9999-4999-8999-999999999999")
    _seed_service_cancellation(dsql, CANCEL_SO_A, SO_A)
    _seed_service_cancellation(dsql, CANCEL_SO_B, SO_B)
    _seed_service_cancellation(dsql, CANCEL_SO_N, SO_N)
    _seed_decomposition_run(
        dsql, "d0000000-0000-4000-8000-0000000000a1", PO_A, service_order_id=SO_A
    )
    _seed_decomposition_run(
        dsql, "d0000000-0000-4000-8000-0000000000b2", PO_B, service_order_id=SO_B
    )
    _seed_decomposition_run(
        dsql, "d0000000-0000-4000-8000-0000000000d4", PO_N, service_order_id=SO_N
    )
    return layout


# ---------------------------------------------------------------------------
# product-ordering: Customer-scoped product-order reads (spec scenarios)
# ---------------------------------------------------------------------------


def test_product_ordering__a_project_manager_lists_only_assigned_customers_orders() -> (
    None
):
    """Scenario: A project manager lists only assigned customers' orders."""
    layout = _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    result = _po_call("GET", f"{PO_COLLECTION}?offset=0&limit=50")
    assert result.status == 200
    assert len(result.body) == 50
    assert result.headers["x-total-count"] == "60"
    assert result.headers["x-result-count"] == "50"
    ids = {item["id"] for item in result.body}
    assert ids <= set(layout["customer_a_ids"])
    assert not (ids & set(layout["customer_b_ids"]))
    assert not (ids & set(layout["cust1_ids"]))
    assert not (ids & set(layout["acme_ids"]))
    assert not (ids & set(layout["no_customer_ids"]))
    assert all(_customer_refs(item) == {CUSTOMER_A} for item in result.body)
    assert len(_policy_calls("po")) == 1


def test_product_ordering__paging_totals_count_only_visible_orders() -> None:
    """Scenario: Paging totals count only visible orders."""
    layout = _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    result = _po_call("GET", f"{PO_COLLECTION}?offset=50&limit=50")
    assert result.status == 200
    assert len(result.body) == 10
    assert result.headers["x-total-count"] == "60"
    assert result.headers["x-result-count"] == "10"
    assert {item["id"] for item in result.body} <= set(layout["customer_a_ids"])
    assert all(_customer_refs(item) == {CUSTOMER_A} for item in result.body)


def test_product_ordering__the_state_filter_counts_only_visible_orders() -> None:
    """Scenario: The state filter counts only visible orders."""
    layout = _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    result = _po_call("GET", f"{PO_COLLECTION}?state=inProgress")
    assert result.status == 200
    assert len(result.body) == 5
    assert result.headers["x-total-count"] == "5"
    assert result.headers["x-result-count"] == "5"
    assert all(item["state"] == "inProgress" for item in result.body)
    assert all(_customer_refs(item) == {CUSTOMER_A} for item in result.body)
    assert {item["id"] for item in result.body} <= set(layout["customer_a_ids"])


def test_product_ordering__a_project_manager_reads_an_assigned_customers_order_by_id() -> (
    None
):
    """Scenario: A project manager reads an assigned customer's order by id."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    result = _po_call("GET", f"{PO_COLLECTION}/{PO_A}")
    assert result.status == 200
    assert result.body["id"] == PO_A
    assert result.body["state"] == "inProgress"
    assert len(result.body.get("productOrderItem") or []) == 2
    assert _customer_refs(result.body) == {CUSTOMER_A}
    calls = _policy_calls("po")
    assert len(calls) == 2
    assert calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert calls[1]["resource"] == {
        "entityType": "ProductOrder",
        "entityId": PO_A,
    }
    assert calls[1]["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    assert _audit_rows("po") == [], "a successful read writes no audit row"


def test_product_ordering__a_project_manager_cannot_read_another_customers_order_by_id() -> (
    None
):
    """Scenario: A project manager cannot read another customer's order by id."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    correlation = "corr-po-other-customer"
    result = _po_call(
        "GET", f"{PO_COLLECTION}/{PO_B}", headers={"X-Correlation-Id": correlation}
    )
    body = _assert_error(result, 403, reason="Forbidden")
    assert body["code"] == "403" and body["reason"] == "Forbidden"
    _assert_no_leak(result, extra=(PO_B,))
    assert result.headers["x-correlation-id"] == correlation
    assert len(_policy_calls("po")) == 2
    rows = _audit_rows("po")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_B}",
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == correlation


def test_product_ordering__a_project_manager_cannot_read_an_order_with_no_customer_reference() -> (
    None
):
    """Scenario: A project manager cannot read an order with no customer
    reference; TM-04: the item decision carries the empty target set with no
    sentinel string."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    correlation = "corr-po-no-customer"
    result = _po_call(
        "GET", f"{PO_COLLECTION}/{PO_N}", headers={"X-Correlation-Id": correlation}
    )
    _assert_error(result, 403, reason="Forbidden")
    _assert_no_leak(result, extra=(PO_N,))
    assert result.headers["x-correlation-id"] == correlation
    calls = _policy_calls("po")
    assert len(calls) == 2
    item_call = calls[1]
    assert item_call["resource"] == {
        "entityType": "ProductOrder",
        "entityId": PO_N,
    }
    assert item_call["context"]["targetCustomers"] == {"set": []}
    assert "targetCustomer" not in item_call["context"]
    assert not _context_has_empty_string(item_call["context"]), (
        "the empty target set must not use an empty-string sentinel (TM-04)"
    )
    rows = _audit_rows("po")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_N}",
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == correlation


def test_product_ordering__a_project_manager_reading_an_unknown_order_id_receives_404() -> (
    None
):
    """Scenario: A project manager reading an unknown order id receives 404."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    result = _po_call(
        "GET",
        f"{PO_COLLECTION}/{UNKNOWN_ID}",
        headers={"X-Correlation-Id": "corr-po-unknown"},
    )
    _assert_error(result, 404)
    assert result.headers["x-correlation-id"] == "corr-po-unknown"
    assert len(_policy_calls("po")) == 1, (
        "the gate decision ran; the load returned none"
    )
    assert _audit_rows("po") == []


def test_product_ordering__a_program_manager_reads_the_union_of_supervised_customers() -> (
    None
):
    """Scenario: A program manager reads the union of supervised customers."""
    layout = _seed_product_layout(po_wsgi.dsql())
    _as(PGM_1)
    result = _po_call("GET", f"{PO_COLLECTION}?limit=100")
    assert result.status == 200
    assert result.headers["x-total-count"] == "77"
    ids = {item["id"] for item in result.body}
    assert ids == set(layout["customer_a_ids"]) | set(layout["customer_b_ids"])
    assert not (ids & set(layout["cust1_ids"]))
    assert not (ids & set(layout["acme_ids"]))
    assert not (ids & set(layout["no_customer_ids"]))
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_B}").status == 200
    denied = _po_call("GET", f"{PO_COLLECTION}/{PO_C1}")
    _assert_error(denied, 403, reason="Forbidden")
    _assert_no_leak(denied, extra=(PO_C1,))


def test_product_ordering__a_caller_holding_a_scoped_role_and_an_unrestricted_role_reads_all_orders() -> (
    None
):
    """Scenario: A caller holding a scoped role and an unrestricted role reads
    all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _as(PM_OPS)
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "384"
    assert listed.headers["x-result-count"] == "50"
    single = _po_call("GET", f"{PO_COLLECTION}/{PO_N}")
    assert single.status == 200
    assert single.body["id"] == PO_N


def test_product_ordering__umbrella_child_and_revision_orders_follow_the_same_customer_rule() -> (
    None
):
    """Scenario: Umbrella, child and revision orders follow the same customer
    rule."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_U, customer=CUSTOMER_A, classification="umbrella")
    _seed_product_order(
        dsql,
        PO_C,
        customer=CUSTOMER_A,
        parent_order_id=PO_U,
        classification="child",
    )
    _seed_product_order(dsql, PO_R, customer=CUSTOMER_A)
    _seed_revision_link(dsql, PO_U, PO_R)
    _seed_product_order(dsql, PO_U2, customer=CUSTOMER_B, classification="umbrella")
    _as(GALAXY_PM)
    for order_id in (PO_U, PO_C, PO_R):
        allowed = _po_call("GET", f"{PO_COLLECTION}/{order_id}")
        assert allowed.status == 200, allowed.body
        assert allowed.body["id"] == order_id
    denied = _po_call("GET", f"{PO_COLLECTION}/{PO_U2}")
    _assert_error(denied, 403, reason="Forbidden")
    _assert_no_leak(denied, extra=(PO_U2,))


def test_product_ordering__the_project_portal_hierarchy_still_reads_a_projects_umbrella_and_child_orders() -> (
    None
):
    """Scenario: The Project Portal hierarchy still reads a project's umbrella
    and child orders."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(
        dsql,
        PO_U,
        customer=CUSTOMER_A,
        classification="umbrella",
        project_external_id="project-a",
    )
    _seed_product_order(
        dsql,
        PO_C,
        customer=CUSTOMER_A,
        parent_order_id=PO_U,
        classification="child",
        project_external_id="project-a",
    )
    _as(GALAXY_PM)
    umbrella = _po_call("GET", f"{PO_COLLECTION}/{PO_U}")
    child = _po_call("GET", f"{PO_COLLECTION}/{PO_C}")
    assert umbrella.status == 200 and umbrella.body["id"] == PO_U
    assert child.status == 200 and child.body["id"] == PO_C


def test_product_ordering__unassignment_removes_order_access_on_the_next_request() -> (
    None
):
    """Scenario: Unassignment removes order access on the next request."""
    dsql = po_wsgi.dsql()
    _seed_product_layout(dsql)
    _as(GALAXY_PM)
    before = _po_call("GET", f"{PO_COLLECTION}/{PO_A}")
    assert before.status == 200
    dsql.tables["identity_customer_assignment"] = [
        row
        for row in dsql.tables.get("identity_customer_assignment", [])
        if not (
            row.get("user_id") == "galaxy-pm" and row.get("customer_key") == CUSTOMER_A
        )
    ]
    after = _po_call("GET", f"{PO_COLLECTION}/{PO_A}")
    _assert_error(after, 403, reason="Forbidden")
    _assert_no_leak(after, extra=(PO_A,))
    rows = _audit_rows("po")
    assert len(rows) == 1
    assert rows[0]["action"] == "request.denied"
    assert rows[0]["target"] == f"ProductOrder:{PO_A}"
    empty_list = _po_call("GET", PO_COLLECTION)
    assert empty_list.status == 200
    assert empty_list.headers["x-total-count"] == "0"
    assert empty_list.body == []


# ---------------------------------------------------------------------------
# product-ordering: customer attribution / revision inheritance
# ---------------------------------------------------------------------------


def test_product_ordering__a_transactional_revision_without_relatedparty_inherits_the_supplemented_orders_customer() -> (
    None
):
    """Scenario: A transactional revision without relatedParty inherits the
    supplemented order's customer."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_T, customer=CUSTOMER_A, state="inProgress")
    _seed_product_order(
        dsql,
        PO_R,
        related_party=[],
        state="inProgress",
        projection=[(CUSTOMER_A, True)],
    )
    _seed_revision_link(dsql, PO_T, PO_R)
    _as(GALAXY_PM)
    allowed = _po_call("GET", f"{PO_COLLECTION}/{PO_R}")
    assert allowed.status == 200
    assert allowed.body["id"] == PO_R
    _as(PM_B)
    denied = _po_call("GET", f"{PO_COLLECTION}/{PO_R}")
    _assert_error(denied, 403, reason="Forbidden")
    _assert_no_leak(denied, extra=(PO_R,))
    _as(GALAXY_PM)
    listed = _po_call("GET", f"{PO_COLLECTION}?state=inProgress")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "2"
    ids = {item["id"] for item in listed.body}
    assert ids == {PO_T, PO_R}


def test_product_ordering__a_revision_of_an_order_with_no_customer_stays_hidden_from_scoped_callers() -> (
    None
):
    """Scenario: A revision of an order with no customer stays hidden from
    scoped callers."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_N, state="inProgress")
    _seed_product_order(dsql, PO_RN, related_party=[], state="inProgress")
    _seed_revision_link(dsql, PO_N, PO_RN)
    _as(GALAXY_PM)
    denied = _po_call("GET", f"{PO_COLLECTION}/{PO_RN}")
    _assert_error(denied, 403, reason="Forbidden")
    _assert_no_leak(denied, extra=(PO_RN,))
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "0"
    assert all(item["id"] != PO_RN for item in listed.body)


def test_product_ordering__a_revision_carrying_its_own_customer_reference_belongs_to_that_customer() -> (
    None
):
    """Scenario: A revision carrying its own customer reference belongs to that
    customer."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_T, customer=CUSTOMER_A)
    _seed_product_order(
        dsql,
        PO_R2,
        related_party=_customer_parties(CUSTOMER_B),
        projection=[(CUSTOMER_B, False)],
    )
    _seed_revision_link(dsql, PO_T, PO_R2)
    _as(PM_B)
    allowed = _po_call("GET", f"{PO_COLLECTION}/{PO_R2}")
    assert allowed.status == 200
    assert allowed.body["id"] == PO_R2
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.headers["x-total-count"] == "1"
    assert [item["id"] for item in listed.body] == [PO_R2]
    _as(GALAXY_PM)
    denied = _po_call("GET", f"{PO_COLLECTION}/{PO_R2}")
    _assert_error(denied, 403, reason="Forbidden")
    _assert_no_leak(denied, extra=(PO_R2,))


def test_product_ordering__changing_an_orders_customer_reference_changes_who_can_read_it() -> (
    None
):
    """Scenario: Changing an order's customer reference changes who can read
    it."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_A, customer=CUSTOMER_A, state="inProgress")
    _as(PM_B)
    before = _po_call("GET", f"{PO_COLLECTION}/{PO_A}")
    _assert_error(before, 403, reason="Forbidden")
    _assert_no_leak(before, extra=(PO_A,))
    _as(ADMIN_1)
    patched = _po_call(
        "PATCH",
        f"{PO_COLLECTION}/{PO_A}",
        json_body={
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": CUSTOMER_B}}
            ]
        },
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    rows = [
        row
        for row in dsql.tables.get("product_order_customer", [])
        if row.get("product_order_id") == PO_A
    ]
    assert {row["customer_key"] for row in rows} == {CUSTOMER_B}
    _as(PM_B)
    pmb_single = _po_call("GET", f"{PO_COLLECTION}/{PO_A}")
    assert pmb_single.status == 200
    pmb_list = _po_call("GET", PO_COLLECTION)
    assert pmb_list.headers["x-total-count"] == "1"
    assert [item["id"] for item in pmb_list.body] == [PO_A]
    _as(GALAXY_PM)
    pma_single = _po_call("GET", f"{PO_COLLECTION}/{PO_A}")
    _assert_error(pma_single, 403, reason="Forbidden")
    _assert_no_leak(pma_single, extra=(PO_A,))
    pma_list = _po_call("GET", PO_COLLECTION)
    assert pma_list.status == 200
    assert pma_list.headers["x-total-count"] == "0"
    assert pma_list.body == []


# ---------------------------------------------------------------------------
# product-ordering: sub-resource reads
# ---------------------------------------------------------------------------


def test_product_ordering__a_project_manager_reads_their_orders_item_relationships() -> (
    None
):
    """Scenario: A project manager reads their order's item relationships."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    result = _po_call("GET", f"{PO_COLLECTION}/{PO_A}/productOrderItemRelationship")
    assert result.status == 200
    assert len(result.body) == 2
    assert result.headers["x-total-count"] == "2"
    assert result.headers["x-result-count"] == "2"
    calls = _policy_calls("po")
    assert len(calls) == 2
    assert calls[1]["resource"] == {
        "entityType": "ProductOrder",
        "entityId": PO_A,
    }
    assert _audit_rows("po") == []


def test_product_ordering__item_relationship_reads_of_an_out_of_scope_order_are_forbidden() -> (
    None
):
    """Scenario: Item-relationship reads of an out-of-scope order are forbidden."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    for order_id in (PO_B, PO_N):
        result = _po_call(
            "GET", f"{PO_COLLECTION}/{order_id}/productOrderItemRelationship"
        )
        _assert_error(result, 403, reason="Forbidden")
        _assert_no_leak(result, extra=(order_id,))
        assert "x-total-count" not in result.headers
        assert "x-result-count" not in result.headers
    rows = _audit_rows("po")
    assert len(rows) == 2
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_B}",
        actor="galaxy-pm",
    )
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_N}",
        actor="galaxy-pm",
    )


def test_product_ordering__cancellation_reads_follow_the_orders_customer() -> None:
    """Scenario: Cancellation reads follow the order's customer."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    allowed = _po_call("GET", f"{PO_CANCEL}/{CANCEL_PO_A}")
    assert allowed.status == 200
    assert allowed.body["id"] == CANCEL_PO_A
    for cancellation_id in (CANCEL_PO_B, CANCEL_PO_N):
        refused = _po_call("GET", f"{PO_CANCEL}/{cancellation_id}")
        _assert_error(refused, 403, reason="Forbidden")
        _assert_no_leak(refused, extra=(cancellation_id, CANCEL_PO_B, CANCEL_PO_N))
    rows = _audit_rows("po")
    assert len(rows) == 2
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_B}",
        actor="galaxy-pm",
    )
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_N}",
        actor="galaxy-pm",
    )


def test_product_ordering__an_unknown_product_order_or_cancellation_id_returns_404() -> (
    None
):
    """Scenario: An unknown product-order or cancellation id returns 404."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    unknown_rel = _po_call(
        "GET", f"{PO_COLLECTION}/{UNKNOWN_ID}/productOrderItemRelationship"
    )
    _assert_error(unknown_rel, 404)
    assert len(_policy_calls("po")) == 1
    unknown_cancel = _po_call("GET", f"{PO_CANCEL}/{UNKNOWN_ID}")
    _assert_error(unknown_cancel, 404)
    assert len(_policy_calls("po")) == 2
    assert _audit_rows("po") == []


def test_product_ordering__malformed_path_ids_404_zero_policy_calls() -> None:
    """Malformed path ids are rejected 404 before any policy decision or SQL."""
    _as(GALAXY_PM)
    for path in (
        f"{PO_COLLECTION}/not-a-uuid",
        f"{PO_COLLECTION}/not-a-uuid/productOrderItemRelationship",
        f"{PO_CANCEL}/not-a-uuid",
    ):
        result = _po_call("GET", path)
        _assert_error(result, 404)
    assert _policy_calls("po") == []
    assert _product_order_sql(po_wsgi.dsql()) == []


# ---------------------------------------------------------------------------
# product-ordering: non-manager readers keep full access
# ---------------------------------------------------------------------------


def test_product_ordering__an_administrator_reads_all_orders_including_orders_with_no_customer() -> (
    None
):
    """Scenario: An administrator reads all orders including orders with no
    customer."""
    _seed_product_layout(po_wsgi.dsql())
    _as(ADMIN_1)
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "384"
    assert listed.headers["x-result-count"] == "50"
    single = _po_call("GET", f"{PO_COLLECTION}/{PO_N}")
    assert single.status == 200
    assert single.body["id"] == PO_N


def test_product_ordering__order_operations_reads_all_orders() -> None:
    """Scenario: Order operations reads all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _as(OPS_1)
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "384"
    single = _po_call("GET", f"{PO_COLLECTION}/{PO_B}")
    assert single.status == 200
    assert single.body["id"] == PO_B


def test_product_ordering__a_machine_caller_reads_all_orders() -> None:
    """Scenario: A machine caller reads all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _as(CLIENT)
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "384"
    single = _po_call("GET", f"{PO_COLLECTION}/{PO_N}")
    assert single.status == 200
    assert single.body["id"] == PO_N


def test_product_ordering__an_internal_read_only_user_reads_all_orders() -> None:
    """Scenario: An internal read-only user reads all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _as(RO_1)
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "384"
    single = _po_call("GET", f"{PO_COLLECTION}/{PO_B}")
    assert single.status == 200
    assert single.body["id"] == PO_B


def test_product_ordering__a_user_holding_none_of_the_scoped_roles_reads_all_orders() -> (
    None
):
    """Scenario: A user holding none of the scoped roles reads all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _as(CAT_1)
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "384"


# ---------------------------------------------------------------------------
# product-ordering: MODIFIED command requirement + audit history unchanged
# ---------------------------------------------------------------------------


def _order_body(external_id: str) -> dict[str, Any]:
    return {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": po_wsgi.ACTIVE_VERSION_ID,
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {
                            "name": "bandwidthMbps",
                            "valueType": "integer",
                            "value": 1000,
                        }
                    ],
                },
            }
        ],
    }


def test_product_ordering__a_policy_denied_caller_cannot_read_orders() -> None:
    """Scenario: A policy-denied caller cannot read orders."""
    _seed_product_layout(po_wsgi.dsql())
    _as(GALAXY_PM)
    _set_policy("po", decision="EXPLICIT_DENY")
    result = _po_call(
        "GET", PO_COLLECTION, headers={"X-Correlation-Id": "corr-po-denied-read"}
    )
    _assert_error(result, 403, reason="Forbidden")
    _assert_no_leak(result, extra=(PO_A,))
    assert result.headers["x-correlation-id"] == "corr-po-denied-read"
    rows = _audit_rows("po")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target="ProductOrderCollection",
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == "corr-po-denied-read"


def test_product_ordering__unauthenticated_submission_is_rejected() -> None:
    """Scenario: Unauthenticated submission is rejected."""
    _as(OPS_1)
    result = _po_call(
        "POST",
        PO_COLLECTION,
        headers={"Authorization": None, "Idempotency-Key": "k-unauth-po"},
        json_body=_order_body("ext-unauth-po"),
    )
    _assert_error(result, 401)
    assert result.body["reason"] == "MissingToken"
    assert not po_wsgi.dsql().tables.get("product_order")


def test_product_ordering__caller_without_order_intake_authorization_is_forbidden() -> (
    None
):
    """Scenario: Caller without order-intake authorization is forbidden."""
    _as(GALAXY_PM)
    _set_policy("po", decision="EXPLICIT_DENY")
    result = _po_call(
        "POST",
        PO_COLLECTION,
        headers={"Idempotency-Key": "k-forbidden-po"},
        json_body=_order_body("ext-forbidden-po"),
    )
    _assert_error(result, 403)
    assert not po_wsgi.dsql().tables.get("product_order")


def test_product_ordering__authorized_machine_caller_is_accepted() -> None:
    """Scenario: Authorized machine caller is accepted."""
    _as(CPQ_M2M_CALLER)
    result = _po_call(
        "POST",
        PO_COLLECTION,
        headers={"Idempotency-Key": "k-machine-po"},
        json_body=_order_body("ext-machine-po"),
    )
    assert result.status == 201, result.body
    assert result.body["state"] == "acknowledged"
    assert len(po_wsgi.dsql().tables.get("product_order", [])) == 1


def _seed_audit_row(
    dsql: Any,
    *,
    entity_id: str,
    entity_type: str = "productOrderItem",
    action: str = "update",
    actor_id: str = "pm-1",
    actor_type: str = "human",
    order_id: str | None = None,
    recorded_at: str = "2027-01-11T14:02:00+00:00",
    row_id: str | None = None,
) -> str:
    resolved_id = row_id or f"audit-{entity_id}-{action}-{recorded_at}"
    dsql.seed(
        "audit_record",
        [
            {
                "id": resolved_id,
                "entity_type": entity_type,
                "entity_id": entity_id,
                "order_id": order_id,
                "action": action,
                "actor_id": actor_id,
                "actor_type": actor_type,
                "correlation_id": "corr-audit-1",
                "old_values": {},
                "new_values": {},
                "context": {},
                "recorded_at": recorded_at,
            }
        ],
    )
    return resolved_id


def test_product_ordering__an_auditor_retrieves_an_items_history() -> None:
    """Scenario: An auditor retrieves an item's history."""
    dsql = po_wsgi.dsql()
    _seed_audit_row(
        dsql,
        entity_id="po-1001-item-2",
        action="update",
        recorded_at="2027-01-10T14:02:00+00:00",
        row_id="audit-item-update-1",
    )
    _seed_audit_row(
        dsql,
        entity_id="po-1001-item-2",
        action="update",
        recorded_at="2027-01-12T14:02:00+00:00",
        row_id="audit-item-update-2",
    )
    _seed_audit_row(
        dsql,
        entity_id="po-1001-item-2",
        action="create",
        recorded_at="2027-01-11T14:02:00+00:00",
        row_id="audit-item-create",
    )
    _as(OPS_1)
    result = _po_call(
        "GET",
        f"{PO_AUDIT}?entityId=po-1001-item-2&action=update",
    )
    assert result.status == 200
    assert result.headers["x-total-count"] == "2"
    assert result.headers["x-result-count"] == "2"
    assert len(result.body) == 2
    assert all(entry["action"] == "update" for entry in result.body)
    assert [entry["id"] for entry in result.body] == [
        "audit-item-update-2",
        "audit-item-update-1",
    ]
    calls = _policy_calls("po")
    assert len(calls) == 1
    assert calls[0]["action"]["actionId"] == "viewProductOrderData"
    assert calls[0]["resource"]["entityType"] == "ProductOrderAudit"


def test_product_ordering__history_is_filtered_by_time_window() -> None:
    """Scenario: History is filtered by time window."""
    dsql = po_wsgi.dsql()
    _seed_audit_row(
        dsql,
        entity_id="po-1001",
        entity_type="productOrder",
        action="update",
        recorded_at="2027-01-05T10:00:00+00:00",
        row_id="audit-jan-05",
        order_id=PO_A,
    )
    _seed_audit_row(
        dsql,
        entity_id="po-1001",
        entity_type="productOrder",
        action="update",
        recorded_at="2027-01-15T10:00:00+00:00",
        row_id="audit-jan-15",
        order_id=PO_A,
    )
    _seed_audit_row(
        dsql,
        entity_id="po-1001",
        entity_type="productOrder",
        action="update",
        recorded_at="2027-02-05T10:00:00+00:00",
        row_id="audit-feb-05",
        order_id=PO_A,
    )
    _as(OPS_1)
    result = _po_call(
        "GET",
        f"{PO_AUDIT}?entityId=po-1001"
        "&createdFrom=2027-01-01T00:00:00Z&createdTo=2027-01-31T23:59:00Z",
    )
    assert result.status == 200
    assert {entry["id"] for entry in result.body} == {"audit-jan-15", "audit-jan-05"}
    assert result.headers["x-total-count"] == "2"
    assert result.headers["x-result-count"] == "2"


def test_product_ordering__an_unauthorized_caller_is_refused() -> None:
    """Scenario: An unauthorized caller is refused."""
    dsql = po_wsgi.dsql()
    _seed_audit_row(
        dsql,
        entity_id="po-1001",
        entity_type="productOrder",
        action="create",
        recorded_at="2027-01-10T10:00:00+00:00",
        row_id="audit-unauth",
    )
    _as(CAT_1)
    result = _po_call(
        "GET",
        f"{PO_AUDIT}?entityId=po-1001",
        headers={"X-Correlation-Id": "corr-audit-unauth"},
    )
    _assert_error(result, 403, reason="Forbidden")
    assert "audit-unauth" not in str(result.body)
    rows = _audit_rows("po")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target="ProductOrderAudit",
        actor="cat-1",
    )
    assert rows[0]["correlation_id"] == "corr-audit-unauth"


def test_product_ordering__history_of_an_unknown_entity_is_not_found() -> None:
    """Scenario: History of an unknown entity is not found."""
    _as(OPS_1)
    result = _po_call("GET", f"{PO_AUDIT}?entityId=po-9999-item-9")
    _assert_error(result, 404)
    assert _audit_rows("po") == []


def test_product_ordering__a_project_manager_cannot_read_audit_history() -> None:
    """Scenario: A project manager cannot read audit history."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_A, customer=CUSTOMER_A)
    _seed_audit_row(
        dsql,
        entity_id=PO_A,
        entity_type="productOrder",
        action="update",
        recorded_at="2027-01-10T10:00:00+00:00",
        row_id="audit-po-a",
        order_id=PO_A,
    )
    _as(GALAXY_PM)
    result = _po_call(
        "GET",
        f"{PO_AUDIT}?entityId={PO_A}",
        headers={"X-Correlation-Id": "corr-audit-pm"},
    )
    body = _assert_error(result, 403, reason="Forbidden")
    assert body["code"] == "403" and body["reason"] == "Forbidden"
    assert "audit-po-a" not in str(result.body)
    assert "po-1001" not in str(result.body)
    rows = _audit_rows("po")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target="ProductOrderAudit",
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == "corr-audit-pm"


def test_product_ordering__audit_history_access_is_unchanged_for_unchanged_callers() -> (
    None
):
    """Audit authorization is unchanged: orderOperations, integrationEngineer
    and admin read it; clients are denied."""
    dsql = po_wsgi.dsql()
    _seed_audit_row(
        dsql,
        entity_id="po-1001",
        entity_type="productOrder",
        action="update",
        recorded_at="2027-01-10T10:00:00+00:00",
        row_id="audit-access",
    )
    for caller in (OPS_1, INT_1, ADMIN_1):
        _as(caller)
        allowed = _po_call("GET", f"{PO_AUDIT}?entityId=po-1001")
        assert allowed.status == 200, f"{caller.subject} should read audit history"
        assert allowed.headers["x-total-count"] == "1"
    _as(CLIENT)
    refused = _po_call("GET", f"{PO_AUDIT}?entityId=po-1001")
    _assert_error(refused, 403, reason="Forbidden")
    assert "audit-access" not in str(refused.body)


# ---------------------------------------------------------------------------
# service-ordering: Customer-scoped service-order reads (spec scenarios)
# ---------------------------------------------------------------------------


def test_service_ordering__a_project_manager_lists_only_assigned_customers_service_orders() -> (
    None
):
    """Scenario: A project manager lists only assigned customers' service
    orders."""
    layout = _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    result = _so_call("GET", f"{SO_COLLECTION}?offset=0&limit=50")
    assert result.status == 200
    assert len(result.body) == 30
    assert result.headers["x-total-count"] == "30"
    assert result.headers["x-result-count"] == "30"
    ids = {item["id"] for item in result.body}
    assert ids <= set(layout["so_a_ids"])
    assert not (ids & set(layout["so_b_ids"]))
    assert not (ids & set(layout["so_c1_ids"]))
    assert not (ids & set(layout["so_n_ids"]))
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in result.body)


def test_service_ordering__service_order_paging_totals_count_only_visible_orders() -> (
    None
):
    """Scenario: Service-order paging totals count only visible orders."""
    layout = _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    result = _so_call("GET", f"{SO_COLLECTION}?offset=20&limit=10")
    assert result.status == 200
    assert len(result.body) == 10
    assert result.headers["x-total-count"] == "30"
    assert result.headers["x-result-count"] == "10"
    assert {item["id"] for item in result.body} <= set(layout["so_a_ids"])
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in result.body)


def test_service_ordering__the_state_filter_counts_only_visible_orders() -> None:
    """Scenario: The state filter counts only visible orders."""
    layout = _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    result = _so_call("GET", f"{SO_COLLECTION}?state=inProgress")
    assert result.status == 200
    assert len(result.body) == 4
    assert result.headers["x-total-count"] == "4"
    assert result.headers["x-result-count"] == "4"
    assert all(item["state"] == "inProgress" for item in result.body)
    assert {item["id"] for item in result.body} <= set(layout["so_a_ids"])


def test_service_ordering__a_service_order_belongs_to_the_customer_of_its_originating_product_order() -> (
    None
):
    """Scenario: A service order belongs to the customer of its originating
    product order."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    allowed = _so_call("GET", f"{SO_COLLECTION}/{SO_A}")
    assert allowed.status == 200
    assert allowed.body["id"] == SO_A
    assert len(allowed.body.get("serviceOrderItem") or []) == 2
    assert allowed.body["relatedEntity"][0]["id"] == PO_A
    calls = _policy_calls("so")
    assert len(calls) == 2
    assert calls[1]["resource"] == {
        "entityType": "ServiceOrder",
        "entityId": SO_A,
    }
    assert calls[1]["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    for order_id, product_order_id in ((SO_B, PO_B), (SO_N, PO_N)):
        refused = _so_call("GET", f"{SO_COLLECTION}/{order_id}")
        _assert_error(refused, 403, reason="Forbidden")
        _assert_no_leak(refused, extra=(order_id, product_order_id))
    rows = _audit_rows("so")
    assert len(rows) == 2
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{SO_B}",
        actor="galaxy-pm",
    )
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{SO_N}",
        actor="galaxy-pm",
    )


def test_service_ordering__service_orders_of_a_child_order_follow_the_same_customer_rule() -> (
    None
):
    """Scenario: Service orders of a child order follow the same customer rule."""
    dsql = so_wsgi.dsql()
    _seed_directory(dsql)
    _seed_service_projection(dsql, PO_CHILD_A, [CUSTOMER_A])
    _seed_service_projection(dsql, PO_CHILD_B, [CUSTOMER_B])
    _seed_service_order(dsql, SO_CHILD_A, product_order_id=PO_CHILD_A)
    _seed_service_order(dsql, SO_CHILD_B, product_order_id=PO_CHILD_B)
    _as(GALAXY_PM)
    allowed = _so_call("GET", f"{SO_COLLECTION}/{SO_CHILD_A}")
    assert allowed.status == 200
    assert allowed.body["id"] == SO_CHILD_A
    refused = _so_call("GET", f"{SO_COLLECTION}/{SO_CHILD_B}")
    _assert_error(refused, 403, reason="Forbidden")
    _assert_no_leak(refused, extra=(SO_CHILD_B, PO_CHILD_B))


def test_service_ordering__a_project_manager_filtering_by_another_customers_product_order_is_refused() -> (
    None
):
    """Scenario: A project manager filtering by another customer's product
    order is refused (unknown and out-of-scope identical)."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    out_of_scope = _so_call(
        "GET",
        f"{SO_COLLECTION}?productOrderId={PO_B}",
        headers={"X-Correlation-Id": "corr-so-filter-b"},
    )
    unknown = _so_call(
        "GET",
        f"{SO_COLLECTION}?productOrderId={UNKNOWN_ID}",
        headers={"X-Correlation-Id": "corr-so-filter-unknown"},
    )
    body_b = _assert_error(out_of_scope, 403, reason="Forbidden")
    body_unknown = _assert_error(unknown, 403, reason="Forbidden")
    assert body_b == body_unknown
    assert out_of_scope.headers["x-correlation-id"] == "corr-so-filter-b"
    assert unknown.headers["x-correlation-id"] == "corr-so-filter-unknown"
    _assert_no_leak(out_of_scope, extra=(PO_B,))
    _assert_no_leak(unknown, extra=(UNKNOWN_ID,))
    assert so_wsgi.dsql().sql_for("FROM service_order") == []
    rows = _audit_rows("so")
    assert len(rows) == 2
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target="ServiceOrderCollection",
        actor="galaxy-pm",
    )
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target="ServiceOrderCollection",
        actor="galaxy-pm",
    )
    assert {row["correlation_id"] for row in rows} == {
        "corr-so-filter-b",
        "corr-so-filter-unknown",
    }


def test_service_ordering__a_project_manager_reading_an_unknown_service_order_id_receives_404() -> (
    None
):
    """Scenario: A project manager reading an unknown service order id receives
    404."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    result = _so_call(
        "GET",
        f"{SO_COLLECTION}/{UNKNOWN_ID}",
        headers={"X-Correlation-Id": "corr-so-unknown"},
    )
    _assert_error(result, 404)
    assert result.headers["x-correlation-id"] == "corr-so-unknown"
    assert len(_policy_calls("so")) == 1
    assert _audit_rows("so") == []


def test_service_ordering__a_program_manager_reads_the_union_of_supervised_customers() -> (
    None
):
    """Scenario: A program manager reads the union of supervised customers."""
    layout = _seed_service_layout(so_wsgi.dsql())
    _as(PGM_1)
    result = _so_call("GET", f"{SO_COLLECTION}?limit=100")
    assert result.status == 200
    assert result.headers["x-total-count"] == "50"
    ids = {item["id"] for item in result.body}
    assert ids == set(layout["so_a_ids"]) | set(layout["so_b_ids"])
    assert not (ids & set(layout["so_c1_ids"]))
    assert not (ids & set(layout["so_n_ids"]))


def test_service_ordering__a_caller_holding_a_scoped_role_and_an_unrestricted_role_reads_all_service_orders() -> (
    None
):
    """Scenario: A caller holding a scoped role and an unrestricted role reads
    all service orders."""
    _seed_service_layout(so_wsgi.dsql())
    _as(PM_OPS)
    listed = _so_call("GET", f"{SO_COLLECTION}?limit=100")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "100"
    assert len(listed.body) == 100
    single = _so_call("GET", f"{SO_COLLECTION}/{SO_N}")
    assert single.status == 200
    assert single.body["id"] == SO_N


def _sync_projection_for_order(
    po_dsql: Any, so_dsql: Any, product_order_id: str
) -> None:
    """Copy the product-order projection rows into the shared-DSQL fake."""
    rows = [
        dict(row)
        for row in po_dsql.tables.get("product_order_customer", [])
        if str(row.get("product_order_id")) == product_order_id
    ]
    so_dsql.tables["product_order_customer"] = [
        row
        for row in so_dsql.tables.get("product_order_customer", [])
        if str(row.get("product_order_id")) != product_order_id
    ] + rows


def test_service_ordering__a_product_order_customer_change_moves_its_service_orders_with_it() -> (
    None
):
    """Scenario: A product order customer change moves its service orders with
    it."""
    po_dsql = po_wsgi.dsql()
    so_dsql = so_wsgi.dsql()
    _seed_directory(po_dsql)
    _seed_directory(so_dsql)
    _seed_product_order(po_dsql, PO_A, customer=CUSTOMER_A, state="inProgress")
    _seed_service_order(so_dsql, SO_A, product_order_id=PO_A, state="inProgress")
    _seed_service_projection(so_dsql, PO_A, [CUSTOMER_A])
    _as(ADMIN_1)
    patched = _po_call(
        "PATCH",
        f"{PO_COLLECTION}/{PO_A}",
        json_body={
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": CUSTOMER_B}}
            ]
        },
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    _sync_projection_for_order(po_dsql, so_dsql, PO_A)
    _as(PM_B)
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_A}").status == 200
    assert _so_call("GET", f"{SO_COLLECTION}/{SO_A}").status == 200
    _as(GALAXY_PM)
    refused_so = _so_call("GET", f"{SO_COLLECTION}/{SO_A}")
    _assert_error(refused_so, 403, reason="Forbidden")
    _assert_no_leak(refused_so, extra=(SO_A, PO_A))
    absent_list = _so_call("GET", SO_COLLECTION)
    assert absent_list.status == 200
    assert absent_list.headers["x-total-count"] == "0"
    assert absent_list.body == []
    refused_po = _po_call("GET", f"{PO_COLLECTION}/{PO_A}")
    _assert_error(refused_po, 403, reason="Forbidden")
    absent_product = _po_call("GET", PO_COLLECTION)
    assert absent_product.status == 200
    assert absent_product.headers["x-total-count"] == "0"


def test_service_ordering__a_service_orders_own_relatedparty_change_does_not_change_its_scope() -> (
    None
):
    """Scenario: A service order's own relatedParty change does not change its
    scope."""
    dsql = so_wsgi.dsql()
    _seed_directory(dsql)
    _seed_service_order(dsql, SO_A, product_order_id=PO_A, state="inProgress")
    _seed_service_projection(dsql, PO_A, [CUSTOMER_A])
    _seed_service_item(dsql, SO_A, item_id="12121212-1212-4212-8212-121212121212")
    _as(ADMIN_1)
    patched = _so_call(
        "PATCH",
        f"{SO_COLLECTION}/{SO_A}",
        json_body={
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": CUSTOMER_B}}
            ]
        },
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    rows = [
        row
        for row in dsql.tables.get("product_order_customer", [])
        if row.get("product_order_id") == PO_A
    ]
    assert {row["customer_key"] for row in rows} == {CUSTOMER_A}, (
        "the projection is product-order owned; a service-order PATCH must not touch it"
    )
    _as(PM_B)
    refused = _so_call("GET", f"{SO_COLLECTION}/{SO_A}")
    _assert_error(refused, 403, reason="Forbidden")
    _assert_no_leak(refused, extra=(SO_A,))
    _as(GALAXY_PM)
    allowed = _so_call("GET", f"{SO_COLLECTION}/{SO_A}")
    assert allowed.status == 200
    assert allowed.body["id"] == SO_A


# ---------------------------------------------------------------------------
# service-ordering: sub-resource reads
# ---------------------------------------------------------------------------


def test_service_ordering__a_project_manager_reads_the_cancellation_of_their_service_order() -> (
    None
):
    """Scenario: A project manager reads the cancellation of their service
    order."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    result = _so_call("GET", f"{SO_CANCEL}/{CANCEL_SO_A}")
    assert result.status == 200
    assert result.body["id"] == CANCEL_SO_A


def test_service_ordering__cancellation_reads_of_out_of_scope_service_orders_are_forbidden() -> (
    None
):
    """Scenario: Cancellation reads of out-of-scope service orders are
    forbidden."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    for cancellation_id, service_order_id in (
        (CANCEL_SO_B, SO_B),
        (CANCEL_SO_N, SO_N),
    ):
        result = _so_call("GET", f"{SO_CANCEL}/{cancellation_id}")
        _assert_error(result, 403, reason="Forbidden")
        _assert_no_leak(result, extra=(cancellation_id, service_order_id))
    rows = _audit_rows("so")
    assert len(rows) == 2
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{SO_B}",
        actor="galaxy-pm",
    )
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrder:{SO_N}",
        actor="galaxy-pm",
    )


def test_service_ordering__decomposition_status_reads_follow_the_product_orders_customer() -> (
    None
):
    """Scenario: Decomposition status reads follow the product order's
    customer."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    allowed = _so_call("GET", f"{SO_DECOMPOSITION}/{PO_A}")
    assert allowed.status == 200
    assert allowed.body["productOrderId"] == PO_A
    assert allowed.body["status"] == "succeeded"
    calls = _policy_calls("so")
    assert len(calls) == 2
    assert calls[1]["resource"] == {
        "entityType": "ServiceOrderDecomposition",
        "entityId": PO_A,
    }
    for product_order_id in (PO_B, PO_N):
        refused = _so_call("GET", f"{SO_DECOMPOSITION}/{product_order_id}")
        _assert_error(refused, 403, reason="Forbidden")
        _assert_no_leak(refused, extra=(product_order_id,))
        assert "failureReport" not in str(refused.body)
    rows = _audit_rows("so")
    assert len(rows) == 2
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrderDecomposition:{PO_B}",
        actor="galaxy-pm",
    )
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ServiceOrderDecomposition:{PO_N}",
        actor="galaxy-pm",
    )


def test_service_ordering__an_unknown_cancellation_or_decomposition_id_returns_404() -> (
    None
):
    """Scenario: An unknown cancellation or decomposition id returns 404."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    unknown_cancel = _so_call("GET", f"{SO_CANCEL}/{UNKNOWN_ID}")
    _assert_error(unknown_cancel, 404)
    assert len(_policy_calls("so")) == 1
    unknown_run = _so_call("GET", f"{SO_DECOMPOSITION}/{UNKNOWN_ID}")
    _assert_error(unknown_run, 404)
    assert len(_policy_calls("so")) == 2
    assert _audit_rows("so") == []


def test_service_ordering__malformed_ids_are_400_or_404_with_zero_policy_calls() -> (
    None
):
    """Malformed ids are rejected before any policy decision (the design's
    malformed ``productOrderId`` mapping is 400 InvalidInput)."""
    _as(GALAXY_PM)
    decomposition = _so_call("GET", f"{SO_DECOMPOSITION}/not-a-uuid")
    body = _assert_error(decomposition, 400)
    assert body["reason"] == "InvalidInput"
    cancellation = _so_call("GET", f"{SO_CANCEL}/not-a-uuid")
    _assert_error(cancellation, 404)
    item = _so_call("GET", f"{SO_COLLECTION}/not-a-uuid")
    _assert_error(item, 404)
    assert _policy_calls("so") == []


# ---------------------------------------------------------------------------
# service-ordering: non-manager readers keep full access
# ---------------------------------------------------------------------------


def test_service_ordering__an_administrator_reads_all_service_orders_including_orders_with_no_customer() -> (
    None
):
    """Scenario: An administrator reads all service orders including orders
    with no customer."""
    _seed_service_layout(so_wsgi.dsql())
    _as(ADMIN_1)
    listed = _so_call("GET", f"{SO_COLLECTION}?limit=100")
    assert listed.status == 200
    assert len(listed.body) == 100
    assert listed.headers["x-total-count"] == "100"
    assert listed.headers["x-result-count"] == "100"
    single = _so_call("GET", f"{SO_COLLECTION}/{SO_N}")
    assert single.status == 200
    assert single.body["id"] == SO_N


def test_service_ordering__order_operations_reads_all_service_orders() -> None:
    """Scenario: Order operations reads all service orders."""
    _seed_service_layout(so_wsgi.dsql())
    _as(OPS_1)
    listed = _so_call("GET", f"{SO_COLLECTION}?limit=100")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "100"
    single = _so_call("GET", f"{SO_COLLECTION}/{SO_B}")
    assert single.status == 200


def test_service_ordering__a_machine_caller_reads_all_service_orders() -> None:
    """Scenario: A machine caller reads all service orders."""
    _seed_service_layout(so_wsgi.dsql())
    _as(CLIENT)
    listed = _so_call("GET", f"{SO_COLLECTION}?limit=100")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "100"
    single = _so_call("GET", f"{SO_COLLECTION}/{SO_N}")
    assert single.status == 200


def test_service_ordering__an_internal_read_only_user_reads_all_service_orders() -> (
    None
):
    """Scenario: An internal read-only user reads all service orders."""
    _seed_service_layout(so_wsgi.dsql())
    _as(RO_1)
    listed = _so_call("GET", f"{SO_COLLECTION}?limit=100")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "100"
    single = _so_call("GET", f"{SO_COLLECTION}/{SO_B}")
    assert single.status == 200


def test_service_ordering__a_user_holding_none_of_the_scoped_roles_reads_all_service_orders() -> (
    None
):
    """Scenario: A user holding none of the scoped roles reads all service
    orders."""
    _seed_service_layout(so_wsgi.dsql())
    _as(CAT_1)
    listed = _so_call("GET", f"{SO_COLLECTION}?limit=100")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "100"


# ---------------------------------------------------------------------------
# service-ordering: MODIFIED read/command requirement scenarios
# ---------------------------------------------------------------------------


def test_service_ordering__a_policy_allowed_project_manager_reads_only_assigned_customers_service_orders() -> (
    None
):
    """Scenario: A policy-allowed project manager reads only assigned
    customers' service orders."""
    layout = _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    result = _so_call("GET", f"{SO_COLLECTION}?limit=50")
    assert result.status == 200
    assert result.headers["x-total-count"] == "30"
    assert {item["id"] for item in result.body} <= set(layout["so_a_ids"])
    assert all(item["relatedEntity"][0]["id"] == PO_A for item in result.body)


def test_service_ordering__a_policy_denied_caller_cannot_read_service_orders() -> None:
    """Scenario: A policy-denied caller cannot read service orders."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    _set_policy("so", decision="EXPLICIT_DENY")
    result = _so_call(
        "GET", SO_COLLECTION, headers={"X-Correlation-Id": "corr-so-denied-read"}
    )
    _assert_error(result, 403, reason="Forbidden")
    _assert_no_leak(result, extra=(SO_A,))
    assert result.headers["x-correlation-id"] == "corr-so-denied-read"
    rows = _audit_rows("so")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target="ServiceOrderCollection",
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == "corr-so-denied-read"


def test_service_ordering__unauthenticated_trigger_is_rejected() -> None:
    """Scenario: Unauthenticated trigger is rejected."""
    result = _so_call(
        "POST",
        SO_DECOMPOSITION,
        headers={"Authorization": None, "Idempotency-Key": "k-unauth-so"},
        json_body={"productOrderId": PO_A},
    )
    _assert_error(result, 401)
    assert result.body["reason"] == "MissingToken"
    assert not so_wsgi.dsql().tables.get("decomposition_run")
    assert not so_wsgi.dsql().tables.get("service_order")


def test_service_ordering__caller_without_service_ordering_authorization_is_forbidden() -> (
    None
):
    """Scenario: Caller without service-ordering authorization is forbidden."""
    so_wsgi.product_orders().orders[PO_A] = so_wsgi.product_order(PO_A)
    _as(GALAXY_PM)
    _set_policy("so", decision="EXPLICIT_DENY")
    result = _so_call(
        "POST",
        SO_DECOMPOSITION,
        headers={"Idempotency-Key": "k-forbidden-so"},
        json_body={"productOrderId": PO_A},
    )
    _assert_error(result, 403)
    assert not so_wsgi.dsql().tables.get("decomposition_run")
    assert not so_wsgi.dsql().tables.get("service_order")


def test_service_ordering__authorized_machine_caller_is_accepted() -> None:
    """Scenario: Authorized machine caller is accepted."""
    so_wsgi.product_orders().orders[PO_A] = so_wsgi.product_order(PO_A)
    _as(SERVICE_M2M_CALLER)
    result = _so_call(
        "POST",
        SO_DECOMPOSITION,
        headers={"Idempotency-Key": "k-machine-so"},
        json_body={"productOrderId": PO_A},
    )
    assert result.status == 201, result.body
    assert result.body["state"] == "acknowledged"
    assert so_wsgi.dsql().tables.get("decomposition_run")
    assert so_wsgi.dsql().tables.get("service_order")


# ---------------------------------------------------------------------------
# identity-access: Order reads are decided by the policy service and fail closed
# ---------------------------------------------------------------------------


def test_identity_access__an_allowed_order_read_proceeds() -> None:
    """Scenario: An allowed order read proceeds."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    product = _po_call("GET", f"{PO_COLLECTION}/{PO_A}")
    service = _so_call("GET", f"{SO_COLLECTION}/{SO_A}")
    assert product.status == 200 and product.body["id"] == PO_A
    assert service.status == 200 and service.body["id"] == SO_A


def test_identity_access__a_denied_order_read_is_refused_with_403() -> None:
    """Scenario: A denied order read is refused with 403."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    product = _po_call("GET", f"{PO_COLLECTION}/{PO_B}")
    service = _so_call("GET", f"{SO_COLLECTION}/{SO_B}")
    _assert_error(product, 403, reason="Forbidden")
    _assert_error(service, 403, reason="Forbidden")
    _assert_no_leak(product, extra=(PO_B,))
    _assert_no_leak(service, extra=(SO_B,))


def test_identity_access__policy_service_outage_fails_closed_on_product_order_reads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario: Policy-service outage fails closed on product-order reads."""
    _seed_product_layout(po_wsgi.dsql())
    _as(ADMIN_1)
    _set_policy("po", raises=RuntimeError("VP timeout"))
    with _correlation_filter(caplog), caplog.at_level(logging.WARNING):
        result = _po_call(
            "GET",
            f"{PO_COLLECTION}?limit=1",
            headers={"X-Correlation-Id": "corr-outage-po"},
        )
    _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert result.headers["x-correlation-id"] == "corr-outage-po"
    _assert_no_leak(result, extra=(PO_A,))
    assert len(_policy_calls("po")) == 1
    correlated = [
        record
        for record in caplog.records
        if getattr(record, "correlation_id", None) == "corr-outage-po"
    ]
    assert correlated, "the failure must be logged with the request correlation id"
    for record in correlated:
        text = _record_text(record)
        for secret in _secrets():
            assert secret not in text
    rows = _audit_rows("po")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target="ProductOrderCollection",
        actor="admin-1",
    )
    assert rows[0]["correlation_id"] == "corr-outage-po"


def test_identity_access__policy_service_outage_fails_closed_on_service_order_reads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Scenario: Policy-service outage fails closed on service-order reads."""
    _seed_service_layout(so_wsgi.dsql())
    _as(ADMIN_1)
    _set_policy("so", raises=RuntimeError("VP timeout"))
    with _correlation_filter(caplog), caplog.at_level(logging.WARNING):
        result = _so_call(
            "GET",
            f"{SO_COLLECTION}?limit=1",
            headers={"X-Correlation-Id": "corr-outage-so"},
        )
    _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert result.headers["x-correlation-id"] == "corr-outage-so"
    _assert_no_leak(result, extra=(SO_A,))
    assert len(_policy_calls("so")) == 1
    correlated = [
        record
        for record in caplog.records
        if getattr(record, "correlation_id", None) == "corr-outage-so"
    ]
    assert correlated, "the failure must be logged with the request correlation id"
    for record in correlated:
        text = _record_text(record)
        for secret in _secrets():
            assert secret not in text
    rows = _audit_rows("so")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target="ServiceOrderCollection",
        actor="admin-1",
    )
    assert rows[0]["correlation_id"] == "corr-outage-so"


def test_identity_access__assignment_change_takes_effect_on_the_next_order_read() -> (
    None
):
    """Scenario: Assignment change takes effect on the next order read."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_B, customer=CUSTOMER_B)
    _as(GALAXY_PM)
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_B}").status == 403
    dsql.seed(
        "identity_customer_assignment",
        [{"user_id": "galaxy-pm", "customer_key": CUSTOMER_B}],
    )
    created = _po_call("GET", f"{PO_COLLECTION}/{PO_B}")
    assert created.status == 200
    assert created.body["id"] == PO_B
    dsql.tables["identity_customer_assignment"] = [
        row
        for row in dsql.tables.get("identity_customer_assignment", [])
        if not (
            row.get("user_id") == "galaxy-pm" and row.get("customer_key") == CUSTOMER_B
        )
    ]
    removed = _po_call("GET", f"{PO_COLLECTION}/{PO_B}")
    _assert_error(removed, 403, reason="Forbidden")


def test_identity_access__role_change_takes_effect_on_the_next_order_read() -> None:
    """Scenario: Role change takes effect on the next order read (fresh token)."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_B, customer=CUSTOMER_B)
    _as(GALAXY_PM)
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_B}").status == 403
    # The old token still carries only customerProjectManager.
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_B}").status == 403
    # A fresh token after the admin role assignment reads unrestricted.
    fresh_admin = Caller(
        kind="user",
        subject="galaxy-pm",
        roles=("customerProjectManager", "admin"),
    )
    _as(fresh_admin)
    allowed = _po_call("GET", f"{PO_COLLECTION}/{PO_B}")
    assert allowed.status == 200
    assert allowed.body["id"] == PO_B


# ---------------------------------------------------------------------------
# identity-access: Customer project managers read only assigned customers
# ---------------------------------------------------------------------------


def test_identity_access__a_project_managers_order_list_contains_only_assigned_customers_orders() -> (
    None
):
    """Scenario: A project manager's order list contains only assigned
    customers' orders."""
    product_layout = _seed_product_layout(po_wsgi.dsql())
    service_layout = _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    product = _po_call("GET", f"{PO_COLLECTION}?limit=50")
    assert product.status == 200
    assert len(product.body) == 50
    assert product.headers["x-total-count"] == "60"
    assert product.headers["x-result-count"] == "50"
    assert {item["id"] for item in product.body} <= set(
        product_layout["customer_a_ids"]
    )
    assert all(_customer_refs(item) == {CUSTOMER_A} for item in product.body)
    service = _so_call("GET", f"{SO_COLLECTION}?limit=50")
    assert service.status == 200
    assert len(service.body) == 30
    assert service.headers["x-total-count"] == "30"
    assert service.headers["x-result-count"] == "30"
    assert {item["id"] for item in service.body} <= set(service_layout["so_a_ids"])


def test_identity_access__a_program_manager_reads_the_union_of_supervised_customers() -> (
    None
):
    """Scenario: A program manager reads the union of supervised customers."""
    product_layout = _seed_product_layout(po_wsgi.dsql())
    _as(PGM_1)
    listed = _po_call("GET", f"{PO_COLLECTION}?limit=100")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "77"
    ids = {item["id"] for item in listed.body}
    assert ids == set(product_layout["customer_a_ids"]) | set(
        product_layout["customer_b_ids"]
    )
    assert not (ids & set(product_layout["cust1_ids"]))
    assert not (ids & set(product_layout["acme_ids"]))
    assert not (ids & set(product_layout["no_customer_ids"]))
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_B}").status == 200
    denied = _po_call("GET", f"{PO_COLLECTION}/{PO_C1}")
    _assert_error(denied, 403, reason="Forbidden")


def test_identity_access__a_direct_read_of_an_unassigned_customers_order_is_forbidden() -> (
    None
):
    """Scenario: A direct read of an unassigned customer's order is forbidden."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    product = _po_call("GET", f"{PO_COLLECTION}/{PO_B}")
    service = _so_call("GET", f"{SO_COLLECTION}/{SO_B}")
    _assert_error(product, 403, reason="Forbidden")
    _assert_error(service, 403, reason="Forbidden")
    _assert_no_leak(product, extra=(PO_B,))
    _assert_no_leak(service, extra=(SO_B,))


def test_identity_access__an_order_with_no_customer_is_not_readable_by_a_project_manager() -> (
    None
):
    """Scenario: An order with no customer is not readable by a project
    manager."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    product = _po_call("GET", f"{PO_COLLECTION}/{PO_N}")
    service = _so_call("GET", f"{SO_COLLECTION}/{SO_N}")
    _assert_error(product, 403, reason="Forbidden")
    _assert_error(service, 403, reason="Forbidden")
    _assert_no_leak(product, extra=(PO_N,))
    _assert_no_leak(service, extra=(SO_N,))


def test_identity_access__a_caller_holding_a_scoped_role_and_an_unrestricted_role_is_not_scoped() -> (
    None
):
    """Scenario: A caller holding a scoped role and an unrestricted role is not
    scoped."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(PM_OPS)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200 and product.headers["x-total-count"] == "384"
    assert service.status == 200 and service.headers["x-total-count"] == "100"
    single = _po_call("GET", f"{PO_COLLECTION}/{PO_N}")
    assert single.status == 200 and single.body["id"] == PO_N


def test_identity_access__a_customer_project_manager_with_no_assignments_reads_an_empty_list() -> (
    None
):
    """Scenario: A customer project manager with no assignments reads an empty
    list."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(PM_EMPTY)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200 and product.body == []
    assert product.headers["x-total-count"] == "0"
    assert product.headers["x-result-count"] == "0"
    assert service.status == 200 and service.body == []
    assert service.headers["x-total-count"] == "0"
    assert service.headers["x-result-count"] == "0"


# ---------------------------------------------------------------------------
# identity-access: Unrestricted order readers keep access to all orders
# ---------------------------------------------------------------------------


def test_identity_access__an_administrator_reads_all_orders_including_orders_with_no_customer() -> (
    None
):
    """Scenario: An administrator reads all orders including orders with no
    customer."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(ADMIN_1)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200 and product.headers["x-total-count"] == "384"
    assert service.status == 200 and service.headers["x-total-count"] == "100"
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_N}").status == 200
    assert _so_call("GET", f"{SO_COLLECTION}/{SO_N}").status == 200


def test_identity_access__order_operations_reads_all_orders() -> None:
    """Scenario: Order operations reads all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(OPS_1)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200 and product.headers["x-total-count"] == "384"
    assert service.status == 200 and service.headers["x-total-count"] == "100"
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_B}").status == 200


def test_identity_access__a_machine_caller_reads_all_orders() -> None:
    """Scenario: A machine caller reads all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(CLIENT)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200 and product.headers["x-total-count"] == "384"
    assert service.status == 200 and service.headers["x-total-count"] == "100"
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_N}").status == 200
    assert _so_call("GET", f"{SO_COLLECTION}/{SO_N}").status == 200


def test_identity_access__an_internal_read_only_user_reads_all_orders() -> None:
    """Scenario: An internal read-only user reads all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(RO_1)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200 and product.headers["x-total-count"] == "384"
    assert service.status == 200 and service.headers["x-total-count"] == "100"
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_B}").status == 200


def test_identity_access__a_user_holding_none_of_the_scoped_roles_reads_all_orders() -> (
    None
):
    """Scenario: A user holding none of the scoped roles reads all orders."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(CAT_1)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200 and product.headers["x-total-count"] == "384"
    assert service.status == 200 and service.headers["x-total-count"] == "100"


# ---------------------------------------------------------------------------
# Role matrix and mixed-role precedence
# ---------------------------------------------------------------------------

_ROLE_MATRIX = [
    pytest.param(GALAXY_PM, 60, 30, id="galaxy-pm"),
    pytest.param(PM_B, 17, 20, id="pm-b"),
    pytest.param(PGM_1, 77, 50, id="pgm-1"),
    pytest.param(PM_OPS, 384, 100, id="pm-ops"),
    pytest.param(PM_EMPTY, 0, 0, id="pm-empty"),
    pytest.param(ADMIN_1, 384, 100, id="admin-1"),
    pytest.param(OPS_1, 384, 100, id="ops-1"),
    pytest.param(RO_1, 384, 100, id="ro-1"),
    pytest.param(CAT_1, 384, 100, id="cat-1"),
    pytest.param(INT_1, 384, 100, id="int-1"),
    pytest.param(CLIENT, 384, 100, id="machine-client"),
]


@pytest.mark.parametrize(("caller", "product_total", "service_total"), _ROLE_MATRIX)
def test_role_matrix__collection_totals(
    caller: Caller, product_total: int, service_total: int
) -> None:
    """The spec role matrix over both order collections."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    _as(caller)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200
    assert service.status == 200
    assert product.headers["x-total-count"] == str(product_total)
    assert service.headers["x-total-count"] == str(service_total)


_MIXED_ROLES = [
    pytest.param(
        ("customerProjectManager", "orderOperations"), id="pm-orderOperations"
    ),
    pytest.param(("customerProjectManager", "admin"), id="pm-admin"),
    pytest.param(
        ("customerProjectManager", "integrationEngineer"), id="pm-integrationEngineer"
    ),
    pytest.param(
        ("customerProjectManager", "internalReadOnly"), id="pm-internalReadOnly"
    ),
    pytest.param(("programManager", "orderOperations"), id="pgm-orderOperations"),
]


@pytest.mark.parametrize("roles", _MIXED_ROLES)
def test_role_matrix__mixed_role_precedence_is_unrestricted(
    roles: tuple[str, ...],
) -> None:
    """A caller holding a scoped role and any unrestricted role reads all."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    caller = Caller(kind="user", subject="mixed-role-user", roles=roles)
    _as(caller)
    product = _po_call("GET", PO_COLLECTION)
    service = _so_call("GET", SO_COLLECTION)
    assert product.status == 200 and product.headers["x-total-count"] == "384"
    assert service.status == 200 and service.headers["x-total-count"] == "100"
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_N}").status == 200


# ---------------------------------------------------------------------------
# TM-01: zero-row inheriting revisions, five-hop chain, clearing, own-ref stop
# ---------------------------------------------------------------------------


def _projection(dsql: Any, order_id: str) -> set[tuple[str, bool]]:
    return {
        (str(row["customer_key"]), bool(row["inherited"]))
        for row in dsql.tables.get("product_order_customer", [])
        if str(row.get("product_order_id")) == order_id
    }


def _patch_related_party(order_id: str, customer_ids: list[str]) -> Any:
    _as(ADMIN_1)
    body = {
        "relatedParty": [
            {"role": "customer", "partyOrPartyRole": {"id": customer}}
            for customer in customer_ids
        ]
    }
    result = _po_call(
        "PATCH",
        f"{PO_COLLECTION}/{order_id}",
        json_body=body,
        content_type="application/merge-patch+json",
    )
    assert result.status == 200, result.body
    return result


def test_tm01__zero_row_revision_of_a_no_customer_order_becomes_readable_and_counted_after_patch() -> (
    None
):
    """TM-01(a): parent of a no-customer order gets a customer via PATCH → its
    no-own-reference zero-row revision becomes readable and counted."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_N, state="inProgress")
    _seed_product_order(dsql, PO_RN, related_party=[], state="inProgress")
    _seed_revision_link(dsql, PO_N, PO_RN)
    assert _projection(dsql, PO_RN) == set()
    _as(PM_B)
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_RN}").status == 403
    _patch_related_party(PO_N, [CUSTOMER_B])
    assert _projection(dsql, PO_RN) == {(CUSTOMER_B, True)}
    _as(PM_B)
    allowed = _po_call("GET", f"{PO_COLLECTION}/{PO_RN}")
    assert allowed.status == 200
    assert allowed.body["id"] == PO_RN
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.headers["x-total-count"] == "2"
    assert {item["id"] for item in listed.body} == {PO_N, PO_RN}
    _as(GALAXY_PM)
    denied = _po_call("GET", f"{PO_COLLECTION}/{PO_RN}")
    _assert_error(denied, 403, reason="Forbidden")
    absent = _po_call("GET", PO_COLLECTION)
    assert absent.headers["x-total-count"] == "0"


def test_tm01__five_hop_inheriting_chain_under_a_patched_root_is_readable_and_counted_in_full() -> (
    None
):
    """TM-01(b): a five-hop chain under a patched root is recopied in full."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    chain = [str(uuid.UUID(int=900000 + index)) for index in range(5)]
    _seed_product_order(dsql, PO_N, state="inProgress")
    previous = PO_N
    for revision_id in chain:
        _seed_product_order(dsql, revision_id, related_party=[], state="inProgress")
        _seed_revision_link(dsql, previous, revision_id)
        previous = revision_id
    _patch_related_party(PO_N, [CUSTOMER_B])
    assert _projection(dsql, PO_N) == {(CUSTOMER_B, False)}
    for revision_id in chain:
        assert _projection(dsql, revision_id) == {(CUSTOMER_B, True)}
    _as(PM_B)
    for order_id in [PO_N, *chain]:
        assert _po_call("GET", f"{PO_COLLECTION}/{order_id}").status == 200
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.headers["x-total-count"] == "6"
    assert {item["id"] for item in listed.body} == {PO_N, *chain}
    _as(GALAXY_PM)
    for order_id in [PO_N, *chain]:
        denied = _po_call("GET", f"{PO_COLLECTION}/{order_id}")
        _assert_error(denied, 403, reason="Forbidden")


def test_tm01__clearing_customer_references_clears_inheriting_descendants_and_hides_them() -> (
    None
):
    """TM-01(c): clearing the parent's customer references clears every
    inheriting descendant and hides them from scoped callers."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_N, state="inProgress")
    _seed_product_order(dsql, PO_RN, related_party=[], state="inProgress")
    _seed_product_order(dsql, PO_R2, related_party=[], state="inProgress")
    _seed_revision_link(dsql, PO_N, PO_RN)
    _seed_revision_link(dsql, PO_RN, PO_R2)
    _patch_related_party(PO_N, [CUSTOMER_B])
    assert _projection(dsql, PO_RN) == {(CUSTOMER_B, True)}
    assert _projection(dsql, PO_R2) == {(CUSTOMER_B, True)}
    _patch_related_party(PO_N, [])
    assert _projection(dsql, PO_N) == set()
    assert _projection(dsql, PO_RN) == set()
    assert _projection(dsql, PO_R2) == set()
    _as(PM_B)
    for order_id in (PO_N, PO_RN, PO_R2):
        denied = _po_call("GET", f"{PO_COLLECTION}/{order_id}")
        _assert_error(denied, 403, reason="Forbidden")
    listed = _po_call("GET", PO_COLLECTION)
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "0"
    assert listed.body == []


def test_tm01__own_reference_revision_stops_propagation() -> None:
    """TM-01(d): an own-reference revision in the chain is untouched and stops
    propagation to its descendants."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_N, state="inProgress")
    _seed_product_order(dsql, PO_RN, related_party=[], state="inProgress")
    _seed_product_order(
        dsql,
        PO_R,
        customer=CUSTOMER_A,
        projection=[(CUSTOMER_A, False)],
    )
    _seed_product_order(
        dsql,
        PO_R2,
        related_party=[],
        projection=[(CUSTOMER_A, True)],
    )
    _seed_revision_link(dsql, PO_N, PO_RN)
    _seed_revision_link(dsql, PO_RN, PO_R)
    _seed_revision_link(dsql, PO_R, PO_R2)
    _patch_related_party(PO_N, [CUSTOMER_B])
    assert _projection(dsql, PO_RN) == {(CUSTOMER_B, True)}
    assert _projection(dsql, PO_R) == {(CUSTOMER_A, False)}, (
        "own-reference revision untouched"
    )
    assert _projection(dsql, PO_R2) == {(CUSTOMER_A, True)}, "descendants not recopied"
    _as(PM_B)
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_RN}").status == 200
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_R}").status == 403
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_R2}").status == 403
    _as(GALAXY_PM)
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_RN}").status == 403
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_R}").status == 200
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_R2}").status == 200


def test_tm01__a_seeded_revision_cycle_terminates_with_deterministic_writes() -> None:
    """TM-01(e): a seeded cycle terminates via the visited set with
    deterministic writes."""
    dsql = po_wsgi.dsql()
    _seed_directory(dsql)
    _seed_product_order(dsql, PO_N, state="inProgress")
    _seed_product_order(dsql, PO_RN, related_party=[], state="inProgress")
    _seed_revision_link(dsql, PO_N, PO_RN)
    _seed_revision_link(dsql, PO_RN, PO_N)
    _patch_related_party(PO_N, [CUSTOMER_B])
    assert _projection(dsql, PO_N) == {(CUSTOMER_B, False)}
    assert _projection(dsql, PO_RN) == {(CUSTOMER_B, True)}
    # A second identical PATCH writes the same deterministic rows.
    _patch_related_party(PO_N, [CUSTOMER_B])
    assert _projection(dsql, PO_N) == {(CUSTOMER_B, False)}
    assert _projection(dsql, PO_RN) == {(CUSTOMER_B, True)}
    _as(PM_B)
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_N}").status == 200
    assert _po_call("GET", f"{PO_COLLECTION}/{PO_RN}").status == 200


# ---------------------------------------------------------------------------
# TM-02: policy outage, directory failure, audit-write failure, order-store
# DSQL failure, and 503 injection per handler group
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op", ALL_OPS)
def test_tm02__gate_outage_is_503_before_load_for_every_read_group(op: str) -> None:
    """TM-02/T-9: a gate outage fails closed before any load — 1 policy call,
    503 PolicyServiceUnavailable, no order-store SQL, one request.unavailable
    audit row."""
    layout = _seed_layout(op)
    component = OP_COMPONENT[op]
    _as(GALAXY_PM)
    _set_policy(component, raises=RuntimeError("VP timeout"))
    correlation = f"corr-gate-outage-{op}"
    result = _op_call(op, layout, headers={"X-Correlation-Id": correlation})
    _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert result.headers["x-correlation-id"] == correlation
    _assert_no_leak(result, extra=(layout["po_a"],))
    calls = _policy_calls(component)
    assert len(calls) == 1
    collection = (
        "ProductOrderCollection" if component == "po" else "ServiceOrderCollection"
    )
    assert calls[0]["resource"] == {"entityType": collection, "entityId": "collection"}
    if component == "po":
        assert _product_order_sql(po_wsgi.dsql()) == []
    else:
        assert _service_order_sql(so_wsgi.dsql()) == []
    rows = _audit_rows(component)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target=collection,
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == correlation


def _item_record_target(op: str, layout: dict[str, Any]) -> tuple[str, str]:
    """(resource type, resource id) of the item decision for ``op``."""
    if op in ("po.item", "po.relationships", "po.cancellation"):
        return "ProductOrder", layout["po_a"]
    if op in ("so.item", "so.cancellation"):
        return "ServiceOrder", layout["so_a"]
    return "ServiceOrderDecomposition", layout["po_a"]


@pytest.mark.parametrize("op", ITEM_OPS)
def test_tm02__item_decision_outage_discards_loaded_rows_and_logs_no_order_data(
    op: str, caplog: pytest.LogCaptureFixture
) -> None:
    """TM-02/T-9: an item-only outage (``on_call=2``) fails closed after the
    gate allowed: 503, 2 policy calls, loaded rows discarded (no order data in
    the body or logs), and a request.unavailable audit row for the record."""
    layout = _seed_layout(op)
    component = OP_COMPONENT[op]
    _as(GALAXY_PM)
    _set_policy(component, raises=RuntimeError("VP timeout"), on_call=2)
    correlation = f"corr-item-outage-{op}"
    with _correlation_filter(caplog), caplog.at_level(logging.WARNING):
        result = _op_call(op, layout, headers={"X-Correlation-Id": correlation})
    _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert result.headers["x-correlation-id"] == correlation
    record_type, record_id = _item_record_target(op, layout)
    _assert_no_leak(result, extra=(record_id,))
    calls = _policy_calls(component)
    assert len(calls) == 2
    assert calls[0]["resource"]["entityType"].endswith("Collection")
    assert calls[1]["resource"] == {"entityType": record_type, "entityId": record_id}
    target = f"{record_type}:{record_id}"
    action = "readProductOrderData" if component == "po" else "readServiceOrderData"
    unavailable = [
        record
        for record in caplog.records
        if record.name == "galaxy_common.policy"
        and record.getMessage() == "authorization decision unavailable; failing closed"
    ]
    assert len(unavailable) == 1
    attrs = _custom_log_attrs(unavailable[0])
    assert attrs["action"] == action
    assert attrs["target"] == target
    assert attrs["correlation_id"] == correlation
    assert set(attrs) <= {"action", "target", "principal", "correlation_id"}
    for record in caplog.records:
        text = _record_text(record)
        for secret in _secrets():
            assert secret not in text
    rows = _audit_rows(component)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target=target,
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == correlation


@pytest.mark.parametrize("component", ["po", "so"])
def test_tm02__directory_failure_inside_authorize_is_503_policy_unavailable_with_audit_row(
    component: str,
) -> None:
    """TM-02: the identity-directory read failing inside ``authorize()`` takes
    the fail-closed path — 0 VP calls, 503 PolicyServiceUnavailable, one
    request.unavailable audit row, and no order-store SQL."""
    dsql = po_wsgi.dsql() if component == "po" else so_wsgi.dsql()
    dsql._fail_on = "identity_customer_assignment"
    _as(GALAXY_PM)
    path = PO_COLLECTION if component == "po" else SO_COLLECTION
    result = (
        _po_call("GET", path, headers={"X-Correlation-Id": "corr-dir-fail"})
        if component == "po"
        else _so_call("GET", path, headers={"X-Correlation-Id": "corr-dir-fail"})
    )
    body = _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert result.headers["x-correlation-id"] == "corr-dir-fail"
    assert _policy_calls(component) == []
    if component == "po":
        assert _product_order_sql(dsql) == []
    else:
        assert _service_order_sql(dsql) == []
    target = "ProductOrderCollection" if component == "po" else "ServiceOrderCollection"
    rows = _audit_rows(component)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target=target,
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == "corr-dir-fail"


@pytest.mark.parametrize("component", ["po", "so"])
def test_tm02__directory_and_audit_failure_inside_authorize_is_contained_500(
    component: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TM-02/TM-05: when the directory outage also breaks the audit write, the
    failure is the contained generic 500 and the request stays denied."""
    dsql = po_wsgi.dsql() if component == "po" else so_wsgi.dsql()
    _as(GALAXY_PM)
    original = dsql.execute

    def execute(sql: str, params: Any = None) -> Any:
        if "identity_customer_assignment" in sql or "identity_audit_entry" in sql:
            dsql.executed.append((sql, params))
            raise RuntimeError("DSQL unavailable")
        return original(sql, params)

    monkeypatch.setattr(dsql, "execute", execute)
    path = PO_COLLECTION if component == "po" else SO_COLLECTION
    result = _po_call("GET", path) if component == "po" else _so_call("GET", path)
    body = _assert_error(result, 500, status_field=False)
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"
    assert _policy_calls(component) == []
    if component == "po":
        assert _product_order_sql(dsql) == []
    else:
        assert _service_order_sql(dsql) == []
    assert _audit_rows(component) == []


@pytest.mark.parametrize("component", ["po", "so"])
def test_tm02__handler_side_scope_lookup_failure_is_503_policy_unavailable_no_audit_row(
    component: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TM-02: a handler-side ``order_scope.customer_scope_for_reads`` failure
    maps to 503 PolicyServiceUnavailable with no audit row after the gate
    allowed; the refusal is logged with the correlation id and no customer
    keys."""
    dsql = po_wsgi.dsql() if component == "po" else so_wsgi.dsql()
    _seed_directory(dsql)
    _as(GALAXY_PM)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("directory unavailable")

    monkeypatch.setattr("galaxy_common.order_scope.customer_scope", fail)
    path = PO_COLLECTION if component == "po" else SO_COLLECTION
    with (
        _correlation_filter(caplog),
        caplog.at_level(logging.WARNING, logger="galaxy_common.order_scope"),
    ):
        result = (
            _po_call("GET", path, headers={"X-Correlation-Id": "corr-scope-fail"})
            if component == "po"
            else _so_call("GET", path, headers={"X-Correlation-Id": "corr-scope-fail"})
        )
    body = _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert result.headers["x-correlation-id"] == "corr-scope-fail"
    assert len(_policy_calls(component)) == 1
    if component == "po":
        assert _product_order_sql(dsql) == []
    else:
        assert _service_order_sql(dsql) == []
    assert _audit_rows(component) == []
    records = [
        record
        for record in caplog.records
        if record.name == "galaxy_common.order_scope"
    ]
    assert len(records) == 1
    attrs = _custom_log_attrs(records[0])
    assert attrs["action"] == "customer_scope_for_reads"
    assert attrs["correlation_id"] == "corr-scope-fail"
    assert set(attrs) <= {"action", "correlation_id"}
    text = _record_text(records[0])
    for secret in _secrets():
        assert secret not in text


def test_tm02__handler_side_scope_lookup_failure_with_product_order_filter_returns_503_no_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TM-02: the service filter path also fails closed on a handler-side scope
    lookup failure before any product-order projection lookup or audit row."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("directory unavailable")

    monkeypatch.setattr("galaxy_common.order_scope.customer_scope", fail)
    result = _so_call(
        "GET",
        f"{SO_COLLECTION}?productOrderId={PO_A}",
        headers={"X-Correlation-Id": "corr-scope-fail-filter"},
    )
    _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert result.headers["x-correlation-id"] == "corr-scope-fail-filter"
    assert len(_policy_calls("so")) == 1
    assert so_wsgi.dsql().sql_for("FROM product_order_customer") == []
    assert so_wsgi.dsql().sql_for("FROM service_order") == []
    assert _audit_rows("so") == []


def test_tm02__filter_refusal_audit_insert_failure_is_contained_500_refusal_stands() -> (
    None,
):
    """TM-02/TM-05: when the filter refusal's audit insert fails, the request
    is a contained generic 500 with no orders, count or order data — the
    refusal still stands."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    so_wsgi.dsql()._fail_on = "INSERT INTO identity_audit_entry"
    result = _so_call(
        "GET",
        f"{SO_COLLECTION}?productOrderId={PO_B}",
        headers={"X-Correlation-Id": "corr-filter-audit-fail"},
    )
    body = _assert_error(result, 500, status_field=False)
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"
    assert "serviceOrder" not in str(result.body)
    assert CUSTOMER_A not in str(result.body)
    assert CUSTOMER_B not in str(result.body)
    assert so_wsgi.dsql().sql_for("FROM service_order") == []
    assert _audit_rows("so") == []
    assert len(_policy_calls("so")) == 1


_ORDER_STORE_CASES = [
    pytest.param("po.list", "FROM product_order WHERE", id="po-list"),
    pytest.param("po.item", "FROM product_order WHERE id = %s", id="po-item"),
    pytest.param(
        "po.relationships", "FROM product_order WHERE id = %s", id="po-relationships"
    ),
    pytest.param(
        "po.cancellation",
        "FROM product_order_cancellation WHERE id = %s",
        id="po-cancellation",
    ),
    pytest.param("so.list", "FROM service_order", id="so-list"),
    pytest.param("so.item", "FROM service_order WHERE id = %s", id="so-item"),
    pytest.param(
        "so.cancellation", "FROM service_order_cancellation", id="so-cancellation"
    ),
    pytest.param("so.decomposition", "FROM decomposition_run", id="so-decomposition"),
]


@pytest.mark.parametrize(("op", "fragment"), _ORDER_STORE_CASES)
def test_tm02__order_store_dsql_failure_is_503_service_unavailable(
    op: str, fragment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TM-02: an order-store DSQL failure maps through ``map_exception`` to 503
    ServiceUnavailable (not PolicyServiceUnavailable), with no count, no order
    data and no audit row; the gate decision already allowed."""
    layout = _seed_layout(op)
    component = OP_COMPONENT[op]
    dsql = po_wsgi.dsql() if component == "po" else so_wsgi.dsql()
    _as(GALAXY_PM)
    original = dsql.execute

    def execute(sql: str, params: Any = None) -> Any:
        if fragment in sql:
            dsql.executed.append((sql, params))
            raise psycopg.OperationalError("connection lost")
        return original(sql, params)

    monkeypatch.setattr(dsql, "execute", execute)
    result = _op_call(
        op,
        layout,
        headers={"X-Correlation-Id": f"corr-order-store-{op}"},
    )
    body = _assert_error(result, 503, reason="ServiceUnavailable")
    assert body["status"] == "503"
    assert result.headers["x-correlation-id"] == f"corr-order-store-{op}"
    _assert_no_leak(result, extra=(layout["po_a"], layout.get("so_a", "")))
    assert len(_policy_calls(component)) == 1
    assert _audit_rows(component) == []


# ---------------------------------------------------------------------------
# TM-03: reserved decision-context keys cannot be overridden via extra_context
# ---------------------------------------------------------------------------


def test_tm03__reserved_extra_context_keys_rejected_before_vp_and_audit() -> None:
    """TM-03: ``authorize()`` rejects a reserved decision-context key supplied
    through ``extra_context`` with ValueError before any VP call or audit."""
    from galaxy_common import auth as auth_module
    from galaxy_common import policy as policy_module

    class RecordingPolicy:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def is_authorized(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            return policy_module.IsAuthorizedResult(decision="ALLOW")

    token = auth_module._current_caller.set(GALAXY_PM)
    try:
        for key in (
            "assignedCustomers",
            "supervisedPMs",
            "targetCustomer",
            "targetCustomers",
        ):
            client = RecordingPolicy()
            with pytest.raises(ValueError):
                policy_module.authorize(
                    action="readProductOrderData",
                    resource="ProductOrderCollection",
                    extra_context={key: "evil"},
                    vp_client=client,
                )
            assert client.calls == [], "the reserved key is rejected before the VP call"
    finally:
        auth_module._current_caller.reset(token)


# ---------------------------------------------------------------------------
# TM-04: empty target set denies without an empty-string sentinel; assignment
# keys are non-empty
# ---------------------------------------------------------------------------


def test_tm04__empty_target_set_denies_scoped_caller_without_empty_string_sentinel() -> (
    None,
):
    """TM-04: the empty target set makes one no-target item decision (context
    targetCustomers = {"set": []}, no targetCustomer key, no "" sentinel) and
    denies a scoped caller while allowing an unrestricted caller."""
    po_dsql = po_wsgi.dsql()
    _seed_directory(po_dsql)
    _seed_product_order(po_dsql, PO_N, state="inProgress")
    _as(GALAXY_PM)
    denied = _po_call("GET", f"{PO_COLLECTION}/{PO_N}")
    _assert_error(denied, 403, reason="Forbidden")
    calls = _policy_calls("po")
    assert len(calls) == 2
    context = calls[1]["context"]
    assert context["targetCustomers"] == {"set": []}
    assert "targetCustomer" not in context
    assert not _context_has_empty_string(context)
    _as(OPS_1)
    allowed = _po_call("GET", f"{PO_COLLECTION}/{PO_N}")
    assert allowed.status == 200
    assert _policy_calls("po")[-1]["context"]["targetCustomers"] == {"set": []}

    so_dsql = so_wsgi.dsql()
    _seed_directory(so_dsql)
    _seed_service_order(so_dsql, SO_N, product_order_id=PO_N, state="inProgress")
    _as(GALAXY_PM)
    denied_so = _so_call("GET", f"{SO_COLLECTION}/{SO_N}")
    _assert_error(denied_so, 403, reason="Forbidden")
    so_calls = _policy_calls("so")
    assert len(so_calls) == 2
    so_context = so_calls[1]["context"]
    assert so_context["targetCustomers"] == {"set": []}
    assert "targetCustomer" not in so_context
    assert not _context_has_empty_string(so_context)
    _as(OPS_1)
    allowed_so = _so_call("GET", f"{SO_COLLECTION}/{SO_N}")
    assert allowed_so.status == 200
    assert so_calls[-1]["context"]["targetCustomers"] == {"set": []}


def test_tm04__seeded_customer_assignment_keys_are_non_empty() -> None:
    """TM-04: every seeded assignment key in both harness fixtures is a
    non-empty string (so the empty-target path needs no ``""`` sentinel)."""
    _seed_product_layout(po_wsgi.dsql())
    _seed_service_layout(so_wsgi.dsql())
    for dsql in (po_wsgi.dsql(), so_wsgi.dsql()):
        rows = dsql.tables.get("identity_customer_assignment", [])
        assert rows, "the fixtures seed customer assignments"
        for row in rows:
            assert isinstance(row.get("customer_key"), str)
            assert row["customer_key"] != ""


# ---------------------------------------------------------------------------
# Refusal integrity and refusal logs (all eight operations)
# ---------------------------------------------------------------------------


def _op_entity_extras(op: str, layout: dict[str, Any]) -> tuple[str, ...]:
    if op == "po.item":
        return (layout["po_a"],)
    if op == "po.relationships":
        return (layout["po_a"],)
    if op == "po.cancellation":
        return (layout["cancel_a"], layout["po_a"])
    if op == "so.item":
        return (layout["so_a"],)
    if op == "so.cancellation":
        return (layout["cancel_so_a"], layout["so_a"])
    if op == "so.decomposition":
        return (layout["po_a"],)
    return ()


@pytest.mark.parametrize("op", ALL_OPS)
def test_refusal_integrity__deny_and_outage_bodies_are_tmf_error_only_no_data_no_counts_correlated(
    op: str,
) -> None:
    """Refusal integrity (T-16/T-17): every 403 and 503 body for all eight
    operations has TMF Error keys only, no order/external/customer/item
    substrings, no count headers, echoes the correlation id, and writes the
    matching identity_audit_entry row."""
    layout = _seed_layout(op)
    component = OP_COMPONENT[op]
    _as(GALAXY_PM)
    collection = (
        "ProductOrderCollection" if component == "po" else "ServiceOrderCollection"
    )
    extras = _op_entity_extras(op, layout)

    _set_policy(component, decision="EXPLICIT_DENY")
    deny_correlation = f"corr-integrity-deny-{op}"
    denied = _op_call(op, layout, headers={"X-Correlation-Id": deny_correlation})
    _assert_error(denied, 403, reason="Forbidden")
    assert denied.headers["x-correlation-id"] == deny_correlation
    _assert_no_leak(denied, extra=extras)
    rows = _audit_rows(component)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=collection,
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == deny_correlation

    _set_policy(component, raises=RuntimeError("VP timeout"))
    outage_correlation = f"corr-integrity-outage-{op}"
    outage = _op_call(op, layout, headers={"X-Correlation-Id": outage_correlation})
    _assert_error(outage, 503, reason="PolicyServiceUnavailable")
    assert outage.headers["x-correlation-id"] == outage_correlation
    _assert_no_leak(outage, extra=extras)
    rows = _audit_rows(component)
    assert len(rows) == 2
    _assert_audit_row(
        rows[1],
        action="request.unavailable",
        outcome="failed",
        target=collection,
        actor="galaxy-pm",
    )
    assert rows[1]["correlation_id"] == outage_correlation


def test_refusal_integrity__success_reads_write_no_audit_rows() -> None:
    """Success reads write no ``identity_audit_entry`` row (denials and 503s
    are the only audited outcomes)."""
    product_layout = _seed_product_layout(po_wsgi.dsql())
    service_layout = _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    for op in PRODUCT_OPS:
        result = _op_call(op, product_layout)
        assert result.status == 200, result.body
    for op in SERVICE_OPS:
        result = _op_call(op, service_layout)
        assert result.status == 200, result.body
    assert _audit_rows("po") == []
    assert _audit_rows("so") == []


def test_refusal_logs__product_deny_carries_action_target_principal_correlation_and_no_order_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Refusal logs carry only action, target, principal and the correlation
    id — never order payload, items, relatedParty, customer keys or external
    ids."""
    _seed_product_layout(po_wsgi.dsql())
    _as(PM_B)
    correlation = "corr-log-po-403"
    with (
        _correlation_filter(caplog),
        caplog.at_level(logging.WARNING, logger="galaxy_common.policy"),
    ):
        denied = _po_call(
            "GET",
            f"{PO_COLLECTION}/{PO_A}",
            headers={"X-Correlation-Id": correlation},
        )
    _assert_error(denied, 403, reason="Forbidden")
    assert denied.headers["x-correlation-id"] == correlation
    denials = [
        record
        for record in caplog.records
        if record.name == "galaxy_common.policy"
        and record.getMessage() == "authorization denied"
    ]
    assert len(denials) == 1
    attrs = _custom_log_attrs(denials[0])
    assert attrs["action"] == "readProductOrderData"
    assert attrs["target"] == f"ProductOrder:{PO_A}"
    assert attrs["principal"] == "pm-b"
    assert attrs["correlation_id"] == correlation
    assert set(attrs) <= {"action", "target", "principal", "correlation_id"}
    text = _record_text(denials[0])
    for secret in _secrets():
        assert secret not in text
    rows = _audit_rows("po")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_A}",
        actor="pm-b",
    )
    assert rows[0]["correlation_id"] == correlation


def test_refusal_logs__service_filter_refusal_carries_action_target_principal_correlation_and_no_order_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The handler-side filter refusal log has the same shape and carries no
    order data."""
    _seed_service_layout(so_wsgi.dsql())
    _as(GALAXY_PM)
    correlation = "corr-log-so-filter"
    with (
        _correlation_filter(caplog),
        caplog.at_level(logging.WARNING, logger="service_ordering.orders"),
    ):
        refused = _so_call(
            "GET",
            f"{SO_COLLECTION}?productOrderId={PO_B}",
            headers={"X-Correlation-Id": correlation},
        )
    _assert_error(refused, 403, reason="Forbidden")
    assert refused.headers["x-correlation-id"] == correlation
    refusals = [
        record
        for record in caplog.records
        if record.name == "service_ordering.orders"
        and record.getMessage() == "authorization denied"
    ]
    assert len(refusals) == 1
    attrs = _custom_log_attrs(refusals[0])
    assert attrs["action"] == "request.denied"
    assert attrs["target"] == "ServiceOrderCollection"
    assert attrs["principal"] == "galaxy-pm"
    assert attrs["correlation_id"] == correlation
    assert set(attrs) <= {"action", "target", "principal", "correlation_id"}
    text = _record_text(refusals[0])
    for secret in _secrets():
        assert secret not in text
    rows = _audit_rows("so")
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target="ServiceOrderCollection",
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == correlation
