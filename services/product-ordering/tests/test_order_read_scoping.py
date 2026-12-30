"""Dedicated product-ordering read-scoping suite (task 3.4, design › Test
design hooks › ``services/product-ordering/tests/``).

Everything is driven through the real router with an **evaluating policy
stand-in** that mirrors the order-read permits (design D2): a collection gate
on ``ProductOrderCollection`` and a record decision on ``ProductOrder``
carrying the order's effective customer keys as ``targetCustomers``. The
in-memory DSQL fake holds the ``product_order`` fixture data, the
``product_order_customer`` projection and the identity directory rows.

Coverage (spec scenarios in ``specs/product-ordering/spec.md`` and
``specs/identity-access/spec.md``; TM-01..TM-04 in
``factory/threat-model.md``):

- the full role matrix (``galaxy-pm``, ``pm-b``, ``pgm-1`` union, ``pm-ops``
  mixed unrestricted, ``pm-empty``, ``admin-1``, ``ops-1``, ``ro-1``,
  ``cat-1``, machine Client) across list/get/relationships/cancellation;
- list/get/relationships/cancellation flows, umbrella/child/revision and
  transactional revision inheritance, the Project Portal hierarchy reads;
- unassignment, assignment and role-change timing;
- VP call counts (1 collection, 2 single/sub-resource, 0 malformed path id);
- the DSQL round-trip budget from design › Data model §3 (no per-row customer
  lookup on collections; count and page share the same scope predicate);
- 503 injection per handler group (gate before load; item-only ``on_call=2``
  with no data and no order data in logs);
- the TM-02 failure matrix (directory failure inside ``authorize()`` → 503
  ``PolicyServiceUnavailable`` plus ``request.unavailable`` audit; handler-side
  ``customer_scope_for_reads`` failure → 503 with no audit row; deny-path
  audit write failure → contained 500 while denied; order-store DSQL failure
  → 503 ``ServiceUnavailable``);
- refusal integrity, refusal logs (action/target/principal/correlation only,
  never order data) and audit rows.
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

from product_ordering import deps, router

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
CANCEL = f"{BASE}/cancelProductOrder"

#: Named fixture orders (valid UUIDs) — the spec's po-a/po-b/po-c1/po-acme/po-n
#: and the revision/umbrella fixtures.
PO_A = "a1b2c3d4-0000-4000-8000-0000000000a1"
PO_B = "b1b2c3d4-0000-4000-8000-0000000000b2"
PO_C1 = "c1b2c3d4-0000-4000-8000-0000000000c1"
PO_ACME = "e1b2c3d4-0000-4000-8000-0000000000e1"
PO_N = "d1b2c3d4-0000-4000-8000-0000000000d4"
PO_T = "b1111111-1111-4111-8111-111111111111"
PO_R = "b2222222-2222-4222-8222-222222222222"
PO_RN = "b3333333-3333-4333-8333-333333333333"
PO_R2 = "b4444444-4444-4444-8444-444444444444"
PO_U = "a1111111-1111-4111-8111-111111111111"
PO_C = "a2222222-2222-4222-8222-222222222222"
PO_U2 = "a3333333-3333-4333-8333-333333333333"
PROJECT_ID = "c1c2d3e4-0000-4000-8000-000000000001"
UNKNOWN_ID = "7f0c0f0e-0000-4000-8000-000000000000"

CUSTOMER_A = "customer-a"
CUSTOMER_B = "customer-b"
CUSTOMER_C1 = "cust-1"
CUSTOMER_ACME = "party-acme"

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

#: Every table the order store/read path touches — used to prove no order load
#: ran after a gate decision (and no per-row lookup on collections).
_ORDER_STORE_TABLES = (
    "product_order",
    "product_order_item",
    "product_order_item_relationship",
    "product_order_customer",
    "product_order_cancellation",
    "product_order_revision",
)


# --------------------------------------------------------------------------
# Evaluating policy stand-in (mirrors the shared Cedar order-read permits)
# --------------------------------------------------------------------------


class _OrderReadPolicyClient:
    """Evaluates the order-read permits for the product-ordering reads.

    Mirrors design D2/D4: Client → allow; unrestricted users (any of
    ``admin``/``orderOperations``/``integrationEngineer``/``internalReadOnly``
    or no scoped role) → allow; a customer-scoped user
    (``customerProjectManager`` or ``programManager`` and none of the four
    unrestricted roles) → allowed on ``ProductOrderCollection`` (the gate
    ignores ``targetCustomers``), and on ``ProductOrder`` only when the context
    carries a non-empty ``targetCustomers`` set intersecting
    ``assignedCustomers``. An empty target set denies a scoped caller.

    Supports scripted fault injection: ``deny_gate`` denies the collection
    gate for scoped callers, ``fail_on_call`` raises on the 1-based call index
    (item-only outage at 2), and ``raises`` fails every call (gate outage).
    When constructed with the fake DSQL it snapshots how many order-store
    statements had run at each decision (proves the gate runs before any load).
    """

    def __init__(
        self,
        *,
        dsql: Any | None = None,
        deny_gate: bool = False,
        fail_on_call: int | None = None,
        raises: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.order_sql_counts: list[int] = []
        self.dsql = dsql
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

    @staticmethod
    def _cedar_strings(value: Any) -> set[str]:
        if not isinstance(value, dict):
            return set()
        return {
            item["string"]
            for item in value.get("set") or []
            if isinstance(item, dict) and isinstance(item.get("string"), str)
        }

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
        if self.dsql is not None:
            self.order_sql_counts.append(len(_order_store_sql(self.dsql)))
        if self.raises is not None:
            raise self.raises
        if self.fail_on_call is not None and len(self.calls) == self.fail_on_call:
            raise RuntimeError("VP timeout")
        if action.get("actionId") != "readProductOrderData":
            return IsAuthorizedResult(decision="IMPLICIT_DENY")
        resource_type = resource.get("entityType")
        if principal.get("entityType") == "Client":
            return IsAuthorizedResult(decision="ALLOW")
        roles = self._roles(entities)
        scoped = bool(roles & _SCOPED_ROLES) and not (roles & _UNRESTRICTED_ROLES)
        if not scoped:
            return IsAuthorizedResult(decision="ALLOW")
        if resource_type == "ProductOrderCollection":
            if self.deny_gate:
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            return IsAuthorizedResult(decision="ALLOW")
        if resource_type == "ProductOrder":
            assigned = self._cedar_strings(context.get("assignedCustomers"))
            targets = self._cedar_strings(context.get("targetCustomers"))
            if targets and assigned & targets:
                return IsAuthorizedResult(decision="ALLOW")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


def _install_policy(
    *,
    dsql: Any | None = None,
    deny_gate: bool = False,
    fail_on_call: int | None = None,
    raises: Exception | None = None,
) -> _OrderReadPolicyClient:
    policy = _OrderReadPolicyClient(
        dsql=dsql,
        deny_gate=deny_gate,
        fail_on_call=fail_on_call,
        raises=raises,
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


def _get(
    order_id: str,
    query: str = "",
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    return _request("GET", f"{COLLECTION}/{order_id}", query=query, headers=headers)


def _list_rel(
    order_id: str,
    query: str = "",
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    return _request(
        "GET",
        f"{COLLECTION}/{order_id}/productOrderItemRelationship",
        query=query,
        headers=headers,
    )


def _get_cancellation(
    cancellation_id: str, *, headers: dict[str, str] | None = None
) -> dict[str, Any]:
    return _request("GET", f"{CANCEL}/{cancellation_id}", headers=headers)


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
        CUSTOMER_ACME,
        "secret-order-description",
        "enterprise-secret",
        "secret-external-id",
        "secret-item-id",
        "relatedParty",
        "productOrderItem",
        "externalId",
    )


def _order_store_sql(dsql: Any) -> list[tuple[str, tuple[Any, ...] | None]]:
    """Executed statements that touch the order store or its projection."""
    entries: list[tuple[str, tuple[Any, ...] | None]] = []
    for sql, params in dsql.executed:
        for table in _ORDER_STORE_TABLES:
            if (
                f"FROM {table}" in sql
                or f"INTO {table}" in sql
                or f"UPDATE {table}" in sql
            ):
                entries.append((sql, params))
                break
    return entries


def _directory_query_count(dsql: Any) -> int:
    return len(
        [
            entry
            for entry in dsql.executed
            if "identity_customer_assignment" in entry[0]
            or "identity_program_assignment" in entry[0]
        ]
    )


# --------------------------------------------------------------------------
# Data seeding
# --------------------------------------------------------------------------


def _customer_parties(customer_id: str) -> list[dict[str, Any]]:
    return [{"role": "customer", "partyOrPartyRole": {"id": customer_id}}]


def _seed_order(
    dsql: Any,
    *,
    order_id: str | None = None,
    customer: str | None = None,
    state: str = "acknowledged",
    created_at: str = "2026-12-06T18:00:00+00:00",
    external_id: str | None = None,
    description: str | None = None,
    category: str | None = None,
    related_party: list[dict[str, Any]] | None = None,
    order_classification: str | None = None,
    parent_order_id: str | None = None,
    project_external_id: str | None = None,
    inherited: bool = False,
    seed_projection: bool = True,
) -> str:
    """Seed one ``product_order`` row and (unless disabled) its projection row.

    When ``related_party`` is given it is the stored payload's ``relatedParty``
    (used for the revision-inheritance fixtures with no own customer
    reference); otherwise ``customer`` builds the customer reference.
    """
    resolved_id = order_id or str(uuid.uuid4())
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
        "id": resolved_id,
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
        "order_classification": order_classification,
        "parent_order_id": parent_order_id,
        "project_external_id": project_external_id,
    }
    dsql.seed("product_order", [row])
    if seed_projection and customer is not None:
        dsql.seed_order_customer(resolved_id, customer, inherited=inherited)
    return resolved_id


def _seed_revision(
    dsql: Any,
    *,
    original_order_id: str,
    revision_order_id: str,
    created_at: str = "2026-12-06T18:00:01+00:00",
) -> None:
    """Insert one ``product_order_revision`` link (original supplements rev)."""
    dsql.seed(
        "product_order_revision",
        [
            {
                "original_order_id": original_order_id,
                "revision_order_id": revision_order_id,
                "created_at": created_at,
            }
        ],
    )


def _seed_item(
    dsql: Any,
    order_id: str,
    *,
    item_key: str = "1",
    item_id: str | None = None,
) -> str:
    resolved_id = item_id or str(uuid.uuid4())
    dsql.seed(
        "product_order_item",
        [
            {
                "id": resolved_id,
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
    return resolved_id


def _seed_relationship(
    dsql: Any,
    order_id: str,
    *,
    item_id: str,
    related_item_id: str,
    relationship_type: str = "bundles",
    relationship_id: str | None = None,
) -> str:
    resolved_id = relationship_id or str(uuid.uuid4())
    dsql.seed(
        "product_order_item_relationship",
        [
            {
                "id": resolved_id,
                "order_id": order_id,
                "item_id": item_id,
                "related_item_id": related_item_id,
                "relationship_type": relationship_type,
                "created_at": "2026-12-06T18:00:02+00:00",
            }
        ],
    )
    return resolved_id


def _seed_items_with_relationships(
    dsql: Any,
    order_id: str,
    *,
    secret_item_id: str | None = None,
) -> tuple[str, str, str, str]:
    """Seed two items and two relationships on ``order_id``.

    Returns ``(item1, item2, relationship1, relationship2)``.
    """
    item1 = _seed_item(dsql, order_id, item_key="1", item_id=secret_item_id)
    item2 = _seed_item(dsql, order_id, item_key="2")
    rel1 = _seed_relationship(
        dsql,
        order_id,
        item_id=item1,
        related_item_id=item2,
        relationship_type="bundles",
    )
    rel2 = _seed_relationship(
        dsql,
        order_id,
        item_id=item2,
        related_item_id=item1,
        relationship_type="reliesOn",
        relationship_id=None,
    )
    return item1, item2, rel1, rel2


def _seed_cancellation(
    dsql: Any,
    order_id: str,
    *,
    reason: str = "Customer withdrew the request",
    cancellation_id: str | None = None,
) -> str:
    resolved_id = cancellation_id or str(uuid.uuid4())
    dsql.seed(
        "product_order_cancellation",
        [
            {
                "id": resolved_id,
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
    return resolved_id


def _seed_scoped_layout(dsql: Any) -> dict[str, Any]:
    """Seed the spec's 384 product orders, the projection and the directory.

    60 ``customer-a`` (5 ``inProgress`` including ``po-a``), 27 ``cust-1``,
    17 ``customer-b`` (7 ``inProgress`` including ``po-b``), 17 ``party-acme``
    and 263 with no customer (9 ``inProgress`` including ``po-n``) = 384.
    Assignments: galaxy-pm→customer-a, pm-b→customer-b, pm-1→customer-a,
    pm-2→customer-b, pm-ops→customer-a; pgm-1 supervises pm-1 and pm-2.
    Returns the named ids and each group's id list.
    """
    base = datetime(2026, 12, 1, tzinfo=UTC)
    layout: dict[str, Any] = {
        "po_a": PO_A,
        "po_b": PO_B,
        "po_c1": PO_C1,
        "po_acme": PO_ACME,
        "po_n": PO_N,
    }
    groups: list[tuple[str | None, int, int, str, str]] = [
        (CUSTOMER_A, 60, 5, PO_A, "customer_a_ids"),
        (CUSTOMER_C1, 27, 0, PO_C1, "cust1_ids"),
        (CUSTOMER_B, 17, 7, PO_B, "customer_b_ids"),
        (CUSTOMER_ACME, 17, 0, PO_ACME, "acme_ids"),
        (None, 263, 9, PO_N, "no_customer_ids"),
    ]
    order_index = 0
    generated = 1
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
            _seed_order(
                dsql,
                order_id=order_id,
                customer=customer,
                state=state,
                created_at=created_at,
            )
            group_ids.append(order_id)
            all_ids.append(order_id)
            order_index += 1
        layout[list_key] = group_ids
    layout["all_ids"] = all_ids
    dsql.seed_customer_assignment("galaxy-pm", CUSTOMER_A)
    dsql.seed_customer_assignment("pm-b", CUSTOMER_B)
    dsql.seed_customer_assignment("pm-1", CUSTOMER_A)
    dsql.seed_customer_assignment("pm-2", CUSTOMER_B)
    dsql.seed_customer_assignment("pm-ops", CUSTOMER_A)
    dsql.seed_program_assignment("pgm-1", "pm-1")
    dsql.seed_program_assignment("pgm-1", "pm-2")
    return layout


# --------------------------------------------------------------------------
# Role matrix — collections
# --------------------------------------------------------------------------

_ROLE_MATRIX = [
    pytest.param(GALAXY_PM, 60, "customer-a", id="galaxy-pm"),
    pytest.param(PM_B, 17, "customer-b", id="pm-b"),
    pytest.param(PGM_1, 77, "a+b", id="pgm-1-union"),
    pytest.param(PM_OPS, 384, "all", id="pm-ops-mixed"),
    pytest.param(PM_EMPTY, 0, "none", id="pm-empty"),
    pytest.param(ADMIN_1, 384, "all", id="admin-1"),
    pytest.param(OPS_1, 384, "all", id="ops-1"),
    pytest.param(RO_1, 384, "all", id="ro-1"),
    pytest.param(CAT_1, 384, "all", id="cat-1"),
    pytest.param(CLIENT, 384, "all", id="machine-client"),
]

_CUSTOMERS_BY_GROUP: dict[str, frozenset[str] | None] = {
    "customer-a": frozenset({CUSTOMER_A}),
    "customer-b": frozenset({CUSTOMER_B}),
    "a+b": frozenset({CUSTOMER_A, CUSTOMER_B}),
    "all": None,
    "none": frozenset(),
}


def _allowed_ids(layout: dict[str, Any], group: str) -> set[str]:
    if group == "customer-a":
        return set(layout["customer_a_ids"])
    if group == "customer-b":
        return set(layout["customer_b_ids"])
    if group == "a+b":
        return set(layout["customer_a_ids"]) | set(layout["customer_b_ids"])
    if group == "all":
        return set(layout["all_ids"])
    return set()


@pytest.mark.parametrize(("caller", "expected_total", "group"), _ROLE_MATRIX)
def test_role_matrix_collection_totals(
    as_caller: Any,
    dsql: Any,
    caller: Caller,
    expected_total: int,
    group: str,
) -> None:
    """The spec role matrix: scoped callers count only their assigned
    customers' orders; unrestricted callers (and the machine Client) count all
    384 including orders with no customer reference; an empty scope is 200
    with zero totals and no order-store query."""
    layout = _seed_scoped_layout(dsql)
    as_caller(caller)
    policy = _install_policy()
    result = _list()
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == str(expected_total)
    expected_result = min(expected_total, 50)
    assert result["headers"]["x-result-count"] == str(expected_result)
    items = _body(result)
    assert len(items) == expected_result
    allowed = _allowed_ids(layout, group)
    all_ids = set(layout["all_ids"])
    returned = {item["id"] for item in items}
    assert returned <= allowed
    assert not (returned & (all_ids - allowed))
    allowed_customers = _CUSTOMERS_BY_GROUP[group]
    if allowed_customers is not None and items:
        for item in items:
            referenced = {
                entry["partyOrPartyRole"]["id"]
                for entry in item.get("relatedParty") or []
            }
            assert referenced <= allowed_customers
    if expected_total == 0:
        # The empty-scope short-circuit issues no count/page or projection SQL.
        assert items == []
        assert _order_store_sql(dsql) == []
        assert dsql.sql_for("SELECT COUNT(*)") == []
    if group == "all":
        # Unrestricted callers keep the existing query: no projection predicate.
        assert dsql.sql_for("product_order_customer") == []
    elif expected_total > 0:
        assert dsql.sql_for("EXISTS (SELECT 1 FROM product_order_customer c")
    # Every collection read makes exactly one gate decision.
    assert len(policy.calls) == 1
    gate = policy.calls[0]
    assert gate["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "readProductOrderData",
    }
    assert gate["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in gate["context"]
    assert _audit_rows(dsql) == []


# --------------------------------------------------------------------------
# Role matrix — single reads
# --------------------------------------------------------------------------

_SINGLE_MATRIX = [
    pytest.param(GALAXY_PM, "po_a", 200, id="galaxy-pm-assigned"),
    pytest.param(GALAXY_PM, "po_b", 403, id="galaxy-pm-other-customer"),
    pytest.param(GALAXY_PM, "po_n", 403, id="galaxy-pm-no-customer"),
    pytest.param(PM_B, "po_b", 200, id="pm-b-assigned"),
    pytest.param(PM_B, "po_a", 403, id="pm-b-other-customer"),
    pytest.param(PM_B, "po_n", 403, id="pm-b-no-customer"),
    pytest.param(PGM_1, "po_a", 200, id="pgm-1-union-a"),
    pytest.param(PGM_1, "po_b", 200, id="pgm-1-union-b"),
    pytest.param(PGM_1, "po_n", 403, id="pgm-1-no-customer"),
    pytest.param(PM_OPS, "po_a", 200, id="pm-ops-a"),
    pytest.param(PM_OPS, "po_n", 200, id="pm-ops-no-customer"),
    pytest.param(PM_EMPTY, "po_a", 403, id="pm-empty-assigned-scope-denied"),
    pytest.param(ADMIN_1, "po_n", 200, id="admin-1-no-customer"),
    pytest.param(OPS_1, "po_b", 200, id="ops-1-b"),
    pytest.param(RO_1, "po_b", 200, id="ro-1-b"),
    pytest.param(CAT_1, "po_n", 200, id="cat-1-no-customer"),
    pytest.param(CLIENT, "po_n", 200, id="client-no-customer"),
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
    orders are 403 with no data; unrestricted callers (and the Client) read any
    order including po-n."""
    layout = _seed_scoped_layout(dsql)
    order_id = layout[order_key]
    policy = _install_policy()
    as_caller(caller)
    result = _get(order_id)
    if expected_status == 200:
        assert result["statusCode"] == 200
        assert _body(result)["id"] == order_id
        assert _audit_rows(dsql) == []
    else:
        body = _assert_error(result, 403, reason="Forbidden")
        assert order_id not in result["body"]
        assert CUSTOMER_A not in result["body"]
        assert CUSTOMER_B not in result["body"]
        rows = _audit_rows(dsql)
        assert len(rows) == 1
        _assert_audit_row(
            rows[0],
            action="request.denied",
            outcome="denied",
            target=f"ProductOrder:{order_id}",
            actor=caller.subject,
        )
        assert body["code"] == "403"
    # Always gate then record decision for an existing order.
    assert len(policy.calls) == 2
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert policy.calls[1]["resource"] == {
        "entityType": "ProductOrder",
        "entityId": order_id,
    }
    expected_target = {"po_a": CUSTOMER_A, "po_b": CUSTOMER_B}.get(order_key)
    if expected_target is None:
        assert policy.calls[1]["context"]["targetCustomers"] == {"set": []}
    else:
        assert policy.calls[1]["context"]["targetCustomers"] == {
            "set": [{"string": expected_target}]
        }


# --------------------------------------------------------------------------
# Role matrix — item relationships and cancellations
# --------------------------------------------------------------------------

_SUB_RESOURCE_MATRIX = [
    pytest.param(GALAXY_PM, "po_a", 200, id="galaxy-pm-assigned"),
    pytest.param(GALAXY_PM, "po_b", 403, id="galaxy-pm-other-customer"),
    pytest.param(GALAXY_PM, "po_n", 403, id="galaxy-pm-no-customer"),
    pytest.param(PM_B, "po_b", 200, id="pm-b-assigned"),
    pytest.param(PM_B, "po_a", 403, id="pm-b-other-customer"),
    pytest.param(PGM_1, "po_b", 200, id="pgm-1-union-b"),
    pytest.param(PGM_1, "po_n", 403, id="pgm-1-no-customer"),
    pytest.param(PM_OPS, "po_n", 200, id="pm-ops-no-customer"),
    pytest.param(PM_EMPTY, "po_a", 403, id="pm-empty-denied"),
    pytest.param(ADMIN_1, "po_n", 200, id="admin-1-no-customer"),
    pytest.param(OPS_1, "po_b", 200, id="ops-1-b"),
    pytest.param(RO_1, "po_b", 200, id="ro-1-b"),
    pytest.param(CAT_1, "po_n", 200, id="cat-1-no-customer"),
    pytest.param(CLIENT, "po_n", 200, id="client-no-customer"),
]


@pytest.mark.parametrize(
    ("caller", "order_key", "expected_status"), _SUB_RESOURCE_MATRIX
)
def test_role_matrix_relationship_reads(
    as_caller: Any,
    dsql: Any,
    caller: Caller,
    order_key: str,
    expected_status: int,
) -> None:
    """The role matrix on item-relationship reads: assigned and unrestricted
    callers see the page (2 relationships); out-of-scope and no-customer orders
    are 403 with no relationship data or count."""
    layout = _seed_scoped_layout(dsql)
    order_id = layout[order_key]
    _seed_items_with_relationships(dsql, PO_A)
    _seed_items_with_relationships(dsql, PO_B)
    _seed_items_with_relationships(dsql, PO_N)
    policy = _install_policy()
    as_caller(caller)
    result = _list_rel(order_id)
    if expected_status == 200:
        assert result["statusCode"] == 200
        assert result["headers"]["x-total-count"] == "2"
        assert result["headers"]["x-result-count"] == "2"
        assert len(_body(result)) == 2
        assert _audit_rows(dsql) == []
    else:
        _assert_error(result, 403, reason="Forbidden")
        assert order_id not in result["body"]
        assert CUSTOMER_A not in result["body"]
        assert CUSTOMER_B not in result["body"]
        assert "relationshipType" not in result["body"]
        rows = _audit_rows(dsql)
        assert len(rows) == 1
        _assert_audit_row(
            rows[0],
            action="request.denied",
            outcome="denied",
            target=f"ProductOrder:{order_id}",
            actor=caller.subject,
        )
    assert len(policy.calls) == 2
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert policy.calls[1]["resource"] == {
        "entityType": "ProductOrder",
        "entityId": order_id,
    }


@pytest.mark.parametrize(
    ("caller", "order_key", "expected_status"), _SUB_RESOURCE_MATRIX
)
def test_role_matrix_cancellation_reads(
    as_caller: Any,
    dsql: Any,
    caller: Caller,
    order_key: str,
    expected_status: int,
) -> None:
    """The role matrix on cancellation reads: assigned and unrestricted callers
    see the cancellation; out-of-scope and no-customer orders are 403 with no
    cancellation data."""
    layout = _seed_scoped_layout(dsql)
    order_id = layout[order_key]
    cancellation_ids = {
        "po_a": _seed_cancellation(dsql, PO_A),
        "po_b": _seed_cancellation(dsql, PO_B),
        "po_n": _seed_cancellation(dsql, PO_N),
    }
    cancellation_id = cancellation_ids[order_key]
    policy = _install_policy()
    as_caller(caller)
    result = _get_cancellation(cancellation_id)
    if expected_status == 200:
        assert result["statusCode"] == 200
        body = _body(result)
        assert body["id"] == cancellation_id
        assert body["productOrder"]["id"] == order_id
        assert _audit_rows(dsql) == []
    else:
        _assert_error(result, 403, reason="Forbidden")
        assert cancellation_id not in result["body"]
        assert order_id not in result["body"]
        assert CUSTOMER_A not in result["body"]
        assert CUSTOMER_B not in result["body"]
        assert "cancellationReason" not in result["body"]
        rows = _audit_rows(dsql)
        assert len(rows) == 1
        _assert_audit_row(
            rows[0],
            action="request.denied",
            outcome="denied",
            target=f"ProductOrder:{order_id}",
            actor=caller.subject,
        )
    assert len(policy.calls) == 2
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert policy.calls[1]["resource"] == {
        "entityType": "ProductOrder",
        "entityId": order_id,
    }


# --------------------------------------------------------------------------
# Collection flows, filters and validation
# --------------------------------------------------------------------------


def test_galaxy_pm_list_scoped_totals_and_paging(as_caller: Any, dsql: Any) -> None:
    """The spec scenarios: galaxy-pm lists the 60 customer-a product orders
    with scoped totals, and paging at offset 50 returns 10 with total 60."""
    layout = _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    first = _list("offset=0&limit=50")
    assert first["statusCode"] == 200
    assert first["headers"]["x-total-count"] == "60"
    assert first["headers"]["x-result-count"] == "50"
    items = _body(first)
    assert len(items) == 50
    assert all(item["relatedParty"] == _customer_parties(CUSTOMER_A) for item in items)
    returned = {item["id"] for item in items}
    hidden = (
        set(layout["cust1_ids"])
        | set(layout["customer_b_ids"])
        | set(layout["acme_ids"])
        | set(layout["no_customer_ids"])
    )
    assert not (returned & hidden)
    assert len(policy.calls) == 1
    assert _audit_rows(dsql) == []

    second = _list("offset=50&limit=50")
    assert second["statusCode"] == 200
    assert second["headers"]["x-total-count"] == "60"
    assert second["headers"]["x-result-count"] == "10"
    page = _body(second)
    assert len(page) == 10
    assert all(item["relatedParty"] == _customer_parties(CUSTOMER_A) for item in page)
    second_returned = {item["id"] for item in page}
    assert not (second_returned & hidden)
    assert returned.isdisjoint(second_returned)
    assert len(policy.calls) == 2  # one gate per request


def test_pgm_list_union_of_supervised_customers(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: pgm-1 (supervising pm-1 and pm-2) reads the 77
    product orders of customer-a and customer-b, never cust-1, party-acme or
    no-customer orders."""
    layout = _seed_scoped_layout(dsql)
    as_caller(PGM_1)
    policy = _install_policy()

    result = _list("limit=100")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "77"
    assert result["headers"]["x-result-count"] == "77"
    items = _body(result)
    assert len(items) == 77
    returned = {item["id"] for item in items}
    hidden = (
        set(layout["cust1_ids"])
        | set(layout["acme_ids"])
        | set(layout["no_customer_ids"])
    )
    assert not (returned & hidden)
    assert returned == _allowed_ids(layout, "a+b")
    assert all(
        {entry["partyOrPartyRole"]["id"] for entry in item.get("relatedParty") or []}
        <= {CUSTOMER_A, CUSTOMER_B}
        for item in items
    )
    assert len(policy.calls) == 1
    # The gate decision context carries the supervised union.
    assert policy.calls[0]["context"]["assignedCustomers"] == {
        "set": [{"string": CUSTOMER_A}, {"string": CUSTOMER_B}]
    }
    assert policy.calls[0]["context"]["supervisedPMs"] == {
        "set": [{"string": "pm-1"}, {"string": "pm-2"}]
    }


def test_state_filter_counts_only_visible_orders(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: the state filter counts only visible orders (5
    customer-a inProgress, not the 7 customer-b or 9 no-customer ones)."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _list("state=inProgress")
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "5"
    assert result["headers"]["x-result-count"] == "5"
    items = _body(result)
    assert len(items) == 5
    assert all(item["state"] == "inProgress" for item in items)
    assert all(item["relatedParty"] == _customer_parties(CUSTOMER_A) for item in items)
    assert len(policy.calls) == 1

    # Count and page share the same predicate and bound scope parameter.
    count_sql = dsql.sql_for("SELECT COUNT(*) FROM product_order")
    page_sql = dsql.sql_for("LIMIT %s OFFSET %s")
    assert len(count_sql) == 1
    assert len(page_sql) == 1
    count_statement, count_params = count_sql[0]
    page_statement, page_params = page_sql[0]
    assert "EXISTS (SELECT 1 FROM product_order_customer c" in count_statement
    assert "EXISTS (SELECT 1 FROM product_order_customer c" in page_statement
    assert count_params == ("inProgress", [CUSTOMER_A])
    assert page_params is not None
    assert page_params[:2] == count_params
    assert "product_order_item" not in count_statement
    assert "state = %s" in count_statement
    assert "state = %s" in page_statement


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
    assert _order_store_sql(dsql) == []
    assert dsql.sql_for("SELECT COUNT(*)") == []
    assert len(policy.calls) == 1
    assert _audit_rows(dsql) == []


@pytest.mark.parametrize(
    "caller", [pytest.param(OPS_1, id="ops"), pytest.param(CLIENT, id="client")]
)
def test_unrestricted_callers_read_all_orders_including_no_customer(
    as_caller: Any, dsql: Any, caller: Caller
) -> None:
    """Unrestricted callers (and the Client) keep the existing query (no
    projection predicate) and read no-customer orders by id."""
    _seed_scoped_layout(dsql)
    as_caller(caller)
    policy = _install_policy()

    listing = _list()
    assert listing["statusCode"] == 200
    assert listing["headers"]["x-total-count"] == "384"
    assert dsql.sql_for("product_order_customer") == []

    read_n = _get(PO_N)
    assert read_n["statusCode"] == 200
    assert _body(read_n)["id"] == PO_N
    assert len(policy.calls) == 3  # one gate for the list + gate/record for the read
    assert _audit_rows(dsql) == []


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("state=bogus", id="state-enum"),
        pytest.param("fields=bogusAttribute", id="unknown-fields"),
        pytest.param("offset=-1", id="negative-offset"),
        pytest.param("limit=0", id="zero-limit"),
        pytest.param("limit=1001", id="over-limit"),
    ],
)
def test_invalid_schema_input_is_400_before_policy(
    as_caller: Any, dsql: Any, query: str
) -> None:
    """Parse/validate first: schema violations are 400 with 0 policy calls and
    0 SQL (nothing reaches the store or the policy service)."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _list(query)
    _assert_error(result, 400, reason="InvalidInput")
    assert policy.calls == []
    assert dsql.executed == []


def test_fields_selection_is_post_query_allow_list(as_caller: Any, dsql: Any) -> None:
    """``fields=`` is a post-query allow-list: the response carries the
    selected attribute plus identity fields, and it never reaches SQL."""
    _seed_scoped_layout(dsql)
    row = next(r for r in dsql.tables["product_order"] if r["id"] == PO_A)
    row["description"] = "seeded description"
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get(PO_A, "fields=description")
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == PO_A
    assert {"id", "href", "@type", "state"} <= set(body)
    assert "description" in body
    assert "relatedParty" not in body
    assert len(policy.calls) == 2
    assert all("fields=" not in sql for sql, _params in dsql.executed)
    assert dsql.sql_for("description = %s") == []
    assert _audit_rows(dsql) == []


# --------------------------------------------------------------------------
# Single read, relationships and cancellation flows
# --------------------------------------------------------------------------


def test_assigned_single_read_returns_order_with_items(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: galaxy-pm reads an assigned product order → 200 with
    its 2 items; gate then record decision carrying the customer-a key."""
    _seed_scoped_layout(dsql)
    _seed_item(dsql, PO_A, item_key="1")
    _seed_item(dsql, PO_A, item_key="2")
    as_caller(GALAXY_PM)
    policy = _install_policy(dsql=dsql)

    result = _get(PO_A)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == PO_A
    assert len(body["productOrderItem"]) == 2
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in gate["context"]
    assert item["action"]["actionId"] == "readProductOrderData"
    assert item["resource"] == {"entityType": "ProductOrder", "entityId": PO_A}
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    assert "targetCustomer" not in item["context"]
    # Gate before any order-store query; record after the load + key lookup.
    assert policy.order_sql_counts[0] == 0
    assert policy.order_sql_counts[1] == 6
    assert _audit_rows(dsql) == []


def test_single_read_out_of_scope_and_no_customer_are_403_with_no_data(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenarios: another customer's order and a no-customer order are
    403 with no order data (targetCustomers carries customer-b / the empty
    set); loaded rows are never serialized on the deny."""
    _seed_scoped_layout(dsql)
    _seed_item(dsql, PO_B, item_key="1")
    _seed_item(dsql, PO_B, item_key="2")
    row_b = next(r for r in dsql.tables["product_order"] if r["id"] == PO_B)
    row_b["description"] = "secret-order-description"
    row_b["category"] = "enterprise-secret"
    row_b["external_id"] = "ext-secret"
    row_b["order_payload"]["externalId"] = [
        {
            "@type": "ExternalIdentifier",
            "owner": "cpq-simulator",
            "externalIdentifierType": "ProductOrder",
            "id": "secret-external-id",
        }
    ]
    _seed_item(dsql, PO_N, item_key="1")
    policy = _install_policy()

    as_caller(GALAXY_PM)
    denied_other = _get(PO_B)
    body = _assert_error(denied_other, 403, reason="Forbidden")
    assert PO_B not in denied_other["body"]
    assert CUSTOMER_B not in denied_other["body"]
    for secret in (
        "secret-order-description",
        "enterprise-secret",
        "secret-external-id",
    ):
        assert secret not in denied_other["body"]
    assert "productOrderItem" not in body
    assert len(policy.calls) == 2
    assert policy.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_B}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_B}",
        actor="galaxy-pm",
    )

    denied_none = _get(PO_N)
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
        target=f"ProductOrder:{PO_N}",
        actor="galaxy-pm",
    )


def test_single_read_unknown_is_404_after_the_gate(as_caller: Any, dsql: Any) -> None:
    """An unknown product order id is 404 after the gate decision only (no
    record decision, no audit row)."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get(UNKNOWN_ID)
    body = _assert_error(result, 404, reason="NotFound")
    assert UNKNOWN_ID not in result["body"]
    assert body["code"] == "404"
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert _audit_rows(dsql) == []


def test_item_decision_receives_sorted_distinct_effective_customer_keys(
    as_caller: Any, dsql: Any
) -> None:
    """The record decision carries the sorted distinct effective customer keys
    of the order (projection rows, never request input)."""
    order_id = _seed_order(dsql, customer=None, state="inProgress")
    dsql.seed_order_customer(order_id, CUSTOMER_B)
    dsql.seed_order_customer(order_id, CUSTOMER_A)
    dsql.seed_customer_assignment("galaxy-pm", CUSTOMER_A)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get(order_id)
    assert result["statusCode"] == 200
    record = policy.calls[1]
    assert record["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_A}, {"string": CUSTOMER_B}]
    }
    assert _audit_rows(dsql) == []


def test_relationships_read_assigned_order_is_200_with_totals(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: galaxy-pm reads their order's item relationships →
    200 with 2 relationship resources and X-Total-Count 2 / X-Result-Count 2."""
    _seed_scoped_layout(dsql)
    _seed_items_with_relationships(dsql, PO_A)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _list_rel(PO_A)
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 2
    assert result["headers"]["x-total-count"] == "2"
    assert result["headers"]["x-result-count"] == "2"
    assert {rel["relationshipType"] for rel in body} == {"bundles", "reliesOn"}
    assert {rel["productOrderItem"]["id"] for rel in body} == {"1", "2"}
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["action"]["actionId"] == "readProductOrderData"
    assert gate["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert "targetCustomers" not in gate["context"]
    assert item["resource"] == {"entityType": "ProductOrder", "entityId": PO_A}
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    assert _audit_rows(dsql) == []


def test_relationships_read_out_of_scope_and_no_customer_are_403_without_data_or_count(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: item-relationship reads of another customer's order
    and of a no-customer order are 403 with no relationship resource or count."""
    _seed_scoped_layout(dsql)
    _seed_items_with_relationships(dsql, PO_B)
    _seed_items_with_relationships(dsql, PO_N)
    policy = _install_policy()

    as_caller(GALAXY_PM)
    denied_other = _list_rel(PO_B)
    body = _assert_error(denied_other, 403, reason="Forbidden")
    assert PO_B not in denied_other["body"]
    assert CUSTOMER_B not in denied_other["body"]
    assert "relationshipType" not in body
    assert "productOrderItem" not in body
    assert len(policy.calls) == 2
    assert policy.calls[1]["resource"] == {
        "entityType": "ProductOrder",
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
        target=f"ProductOrder:{PO_B}",
        actor="galaxy-pm",
    )

    denied_none = _list_rel(PO_N)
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
        target=f"ProductOrder:{PO_N}",
        actor="galaxy-pm",
    )


def test_relationships_read_unknown_order_is_404_after_gate(
    as_caller: Any, dsql: Any
) -> None:
    """An unknown order for the relationship list is 404 after the gate only."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _list_rel(UNKNOWN_ID)
    _assert_error(result, 404, reason="NotFound")
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert _audit_rows(dsql) == []


def test_cancellation_read_assigned_is_200(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: galaxy-pm reads the cancellation of their order →
    200; gate then record decision on the parent product order."""
    _seed_scoped_layout(dsql)
    cancellation_id = _seed_cancellation(dsql, PO_A)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    result = _get_cancellation(cancellation_id)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == cancellation_id
    assert body["productOrder"]["id"] == PO_A
    assert len(policy.calls) == 2
    gate, item = policy.calls
    assert gate["resource"]["entityType"] == "ProductOrderCollection"
    assert item["resource"] == {"entityType": "ProductOrder", "entityId": PO_A}
    assert item["context"]["targetCustomers"] == {"set": [{"string": CUSTOMER_A}]}
    assert _audit_rows(dsql) == []


def test_cancellation_read_out_of_scope_and_no_customer_are_403_no_data(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: cancellations of another customer's order and of a
    no-customer order are 403 with no cancellation data; the audit target is
    the parent product order id."""
    _seed_scoped_layout(dsql)
    c_a = _seed_cancellation(dsql, PO_A, reason="secret-cancel-reason")
    c_n = _seed_cancellation(dsql, PO_N)
    policy = _install_policy()

    as_caller(PM_B)
    denied_other = _get_cancellation(c_a)
    body = _assert_error(denied_other, 403, reason="Forbidden")
    assert c_a not in denied_other["body"]
    assert PO_A not in denied_other["body"]
    assert CUSTOMER_A not in denied_other["body"]
    assert "secret-cancel-reason" not in denied_other["body"]
    assert "cancellationReason" not in body
    assert len(policy.calls) == 2
    assert policy.calls[1]["resource"] == {
        "entityType": "ProductOrder",
        "entityId": PO_A,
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
        target=f"ProductOrder:{PO_A}",
        actor="pm-b",
    )

    as_caller(GALAXY_PM)
    denied_none = _get_cancellation(c_n)
    _assert_error(denied_none, 403, reason="Forbidden")
    assert c_n not in denied_none["body"]
    assert PO_N not in denied_none["body"]
    assert len(policy.calls) == 4
    assert policy.calls[3]["context"]["targetCustomers"] == {"set": []}
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    _assert_audit_row(
        rows[1],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_N}",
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
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert _audit_rows(dsql) == []


# --------------------------------------------------------------------------
# Umbrella, child, revision and Portal hierarchy reads
# --------------------------------------------------------------------------


def test_umbrella_child_and_revision_orders_follow_the_same_customer_rule(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: po-u (umbrella, customer-a), po-c (child, customer-a)
    and po-r (revision supplementing po-u with customer-a) are 200 for
    galaxy-pm, while po-u2 (umbrella, customer-b) is 403 with no data."""
    _seed_order(
        dsql,
        order_id=PO_U,
        customer=CUSTOMER_A,
        state="inProgress",
        order_classification="umbrella",
    )
    _seed_order(
        dsql,
        order_id=PO_C,
        customer=CUSTOMER_A,
        state="inProgress",
        order_classification="child",
        parent_order_id=PO_U,
    )
    _seed_order(
        dsql,
        order_id=PO_R,
        customer=None,
        state="inProgress",
        order_classification="umbrellaRevision",
        seed_projection=False,
    )
    _seed_revision(dsql, original_order_id=PO_U, revision_order_id=PO_R)
    dsql.seed_order_customer(PO_R, CUSTOMER_A, inherited=True)
    _seed_order(
        dsql,
        order_id=PO_U2,
        customer=CUSTOMER_B,
        state="inProgress",
        order_classification="umbrella",
    )
    dsql.seed_customer_assignment("galaxy-pm", CUSTOMER_A)
    dsql.seed_customer_assignment("pm-b", CUSTOMER_B)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    for order_id in (PO_U, PO_C, PO_R):
        allowed = _get(order_id)
        assert allowed["statusCode"] == 200
        assert _body(allowed)["id"] == order_id

    denied = _get(PO_U2)
    _assert_error(denied, 403, reason="Forbidden")
    assert PO_U2 not in denied["body"]
    assert CUSTOMER_B not in denied["body"]
    assert len(policy.calls) == 8  # 3 x 2 allowed decisions + 2 for the deny
    assert policy.calls[7]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_B}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_U2}",
        actor="galaxy-pm",
    )


def test_portal_hierarchy_reads_umbrella_and_child_orders(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: the Project Portal hierarchy panel (galaxy-pm) reads
    the project's umbrella ``po-u`` and child ``po-c`` orders — both carry the
    project's customer-a, so both stay 200 with their hierarchy fields."""
    _seed_order(
        dsql,
        order_id=PO_U,
        customer=CUSTOMER_A,
        state="inProgress",
        order_classification="umbrella",
        project_external_id=PROJECT_ID,
    )
    _seed_order(
        dsql,
        order_id=PO_C,
        customer=CUSTOMER_A,
        state="inProgress",
        order_classification="child",
        parent_order_id=PO_U,
        project_external_id=PROJECT_ID,
    )
    dsql.seed_customer_assignment("galaxy-pm", CUSTOMER_A)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    umbrella = _get(PO_U)
    assert umbrella["statusCode"] == 200
    umbrella_body = _body(umbrella)
    assert umbrella_body["id"] == PO_U
    assert umbrella_body["orderClassification"] == "umbrella"
    assert umbrella_body["projectReference"]["id"] == PROJECT_ID

    child = _get(PO_C)
    assert child["statusCode"] == 200
    child_body = _body(child)
    assert child_body["id"] == PO_C
    assert child_body["orderClassification"] == "child"
    assert child_body["parentOrderReference"]["id"] == PO_U
    assert child_body["projectReference"]["id"] == PROJECT_ID

    assert len(policy.calls) == 4
    assert _audit_rows(dsql) == []


# --------------------------------------------------------------------------
# Transactional revision inheritance
# --------------------------------------------------------------------------


def _seed_transactional_revisions(dsql: Any) -> None:
    """Seed po-t (customer-a), its inheriting revision po-r (no relatedParty,
    inherited customer-a row), its own-reference revision po-r2 (customer-b),
    and po-n (no customer) with its zero-row revision po-rn."""
    _seed_order(dsql, order_id=PO_T, customer=CUSTOMER_A, state="inProgress")
    _seed_order(
        dsql,
        order_id=PO_R,
        customer=None,
        state="inProgress",
        seed_projection=False,
    )
    _seed_revision(dsql, original_order_id=PO_T, revision_order_id=PO_R)
    dsql.seed_order_customer(PO_R, CUSTOMER_A, inherited=True)
    _seed_order(
        dsql,
        order_id=PO_R2,
        customer=CUSTOMER_B,
        state="inProgress",
    )
    _seed_revision(
        dsql,
        original_order_id=PO_T,
        revision_order_id=PO_R2,
        created_at="2026-12-06T18:00:02+00:00",
    )
    _seed_order(dsql, order_id=PO_N, customer=None, state="inProgress")
    _seed_order(
        dsql,
        order_id=PO_RN,
        customer=None,
        state="inProgress",
        seed_projection=False,
    )
    _seed_revision(
        dsql,
        original_order_id=PO_N,
        revision_order_id=PO_RN,
        created_at="2026-12-06T18:00:03+00:00",
    )
    dsql.seed_customer_assignment("galaxy-pm", CUSTOMER_A)
    dsql.seed_customer_assignment("pm-b", CUSTOMER_B)


def test_transactional_revision_without_related_party_inherits_customer(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: po-r (no customer reference of its own) belongs to
    the supplemented order's customer-a — 200 for galaxy-pm, 403 for pm-b, and
    counted in galaxy-pm's state-filtered list."""
    _seed_transactional_revisions(dsql)
    policy = _install_policy()

    as_caller(GALAXY_PM)
    allowed = _get(PO_R)
    assert allowed["statusCode"] == 200
    assert _body(allowed)["id"] == PO_R
    assert len(policy.calls) == 2
    assert policy.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_A}]
    }
    assert _audit_rows(dsql) == []

    as_caller(PM_B)
    denied = _get(PO_R)
    _assert_error(denied, 403, reason="Forbidden")
    assert PO_R not in denied["body"]
    assert CUSTOMER_A not in denied["body"]
    assert len(policy.calls) == 4
    assert policy.calls[3]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_A}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_R}",
        actor="pm-b",
    )

    as_caller(GALAXY_PM)
    listing = _list("state=inProgress&limit=100")
    assert listing["statusCode"] == 200
    assert listing["headers"]["x-total-count"] == "2"
    assert listing["headers"]["x-result-count"] == "2"
    returned = {item["id"] for item in _body(listing)}
    assert returned == {PO_T, PO_R}
    assert len(policy.calls) == 5


def test_revision_of_no_customer_order_stays_hidden(as_caller: Any, dsql: Any) -> None:
    """The spec scenario: po-rn (a revision of the no-customer po-n, with no
    customer reference of its own) is 403 for galaxy-pm and absent from the
    collection."""
    _seed_transactional_revisions(dsql)
    policy = _install_policy()
    as_caller(GALAXY_PM)

    denied = _get(PO_RN)
    _assert_error(denied, 403, reason="Forbidden")
    assert PO_RN not in denied["body"]
    assert PO_N not in denied["body"]
    assert len(policy.calls) == 2
    assert policy.calls[1]["context"]["targetCustomers"] == {"set": []}
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_RN}",
        actor="galaxy-pm",
    )

    listing = _list("limit=100")
    assert listing["statusCode"] == 200
    assert listing["headers"]["x-total-count"] == "2"
    returned = {item["id"] for item in _body(listing)}
    assert PO_RN not in returned
    assert PO_N not in returned


def test_revision_with_own_customer_belongs_to_that_customer(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenario: po-r2 (a revision of po-t carrying its own customer
    reference customer-b) is 200 for pm-b and 403 for galaxy-pm."""
    _seed_transactional_revisions(dsql)
    policy = _install_policy()

    as_caller(PM_B)
    allowed = _get(PO_R2)
    assert allowed["statusCode"] == 200
    assert _body(allowed)["id"] == PO_R2
    assert len(policy.calls) == 2
    assert policy.calls[1]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_B}]
    }
    assert _audit_rows(dsql) == []

    as_caller(GALAXY_PM)
    denied = _get(PO_R2)
    _assert_error(denied, 403, reason="Forbidden")
    assert PO_R2 not in denied["body"]
    assert CUSTOMER_B not in denied["body"]
    assert len(policy.calls) == 4
    assert policy.calls[3]["context"]["targetCustomers"] == {
        "set": [{"string": CUSTOMER_B}]
    }
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_R2}",
        actor="galaxy-pm",
    )


# --------------------------------------------------------------------------
# Assignment and role-change timing
# --------------------------------------------------------------------------


def test_unassignment_removes_access_on_the_next_request(
    as_caller: Any, dsql: Any
) -> None:
    """The spec scenarios: assignment changes take effect on the next request
    (the scope is read at decision time, never cached) — unassignment removes
    collection and direct-read access on the next request."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    assert _list()["headers"]["x-total-count"] == "60"
    assert _get(PO_A)["statusCode"] == 200

    # Unassign galaxy-pm.
    dsql.tables["identity_customer_assignment"] = [
        row
        for row in dsql.tables["identity_customer_assignment"]
        if row["user_id"] != "galaxy-pm"
    ]
    dsql.executed.clear()
    after_list = _list()
    assert after_list["statusCode"] == 200
    assert _body(after_list) == []
    assert after_list["headers"]["x-total-count"] == "0"
    assert _order_store_sql(dsql) == []  # short-circuit, no order-store SQL
    denied = _get(PO_A)
    _assert_error(denied, 403, reason="Forbidden")
    assert PO_A not in denied["body"]
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.denied",
        outcome="denied",
        target=f"ProductOrder:{PO_A}",
        actor="galaxy-pm",
    )
    assert len(policy.calls) == 6  # initial 1+2; after unassignment 1+2

    # Re-assignment takes effect on the next request too.
    dsql.seed_customer_assignment("galaxy-pm", CUSTOMER_A)
    assert _list()["headers"]["x-total-count"] == "60"
    assert _get(PO_A)["statusCode"] == 200


def test_assignment_change_takes_effect_on_the_next_order_read(
    as_caller: Any, dsql: Any
) -> None:
    """The identity spec scenario: an assignment to customer-b lets galaxy-pm
    read po-b (200), and removing it refuses the next read (403) — no
    redeployment, no cache."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    assert _get(PO_B)["statusCode"] == 403

    dsql.seed_customer_assignment("galaxy-pm", CUSTOMER_B)
    allowed = _get(PO_B)
    assert allowed["statusCode"] == 200
    assert _body(allowed)["id"] == PO_B

    dsql.tables["identity_customer_assignment"] = [
        row
        for row in dsql.tables["identity_customer_assignment"]
        if not (row["user_id"] == "galaxy-pm" and row["customer_key"] == CUSTOMER_B)
    ]
    denied = _get(PO_B)
    _assert_error(denied, 403, reason="Forbidden")
    assert PO_B not in denied["body"]
    assert len(policy.calls) == 6
    rows = _audit_rows(dsql)
    assert len(rows) == 2
    assert rows[1]["target"] == f"ProductOrder:{PO_B}"
    assert rows[1]["actor"] == "galaxy-pm"


def test_role_change_with_a_fresh_token_is_unrestricted(
    as_caller: Any, dsql: Any
) -> None:
    """The identity spec scenario: a caller who changes from scoped to an
    unrestricted role (fresh token/principal) reads every order."""
    _seed_scoped_layout(dsql)
    _install_policy()

    as_caller(GALAXY_PM)
    assert _list()["headers"]["x-total-count"] == "60"

    as_caller(PM_OPS)  # customerProjectManager + orderOperations → unrestricted
    result = _list()
    assert result["headers"]["x-total-count"] == "384"
    assert _get(PO_N)["statusCode"] == 200


# --------------------------------------------------------------------------
# VP call counts and malformed path ids
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "expected_status"),
    [
        pytest.param(f"{COLLECTION}/not-a-uuid", 404, id="product-order"),
        pytest.param(
            f"{COLLECTION}/not-a-uuid/productOrderItemRelationship",
            404,
            id="relationship",
        ),
        pytest.param(f"{CANCEL}/not-a-uuid", 404, id="cancellation"),
    ],
)
def test_malformed_path_ids_make_zero_policy_calls_and_zero_sql(
    as_caller: Any, dsql: Any, path: str, expected_status: int
) -> None:
    """Parse/validate first: a malformed path id is a 404 with 0 policy calls
    and 0 SQL (no resource is addressed)."""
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
    _seed_scoped_layout(dsql)
    _seed_items_with_relationships(dsql, PO_A)
    c_a = _seed_cancellation(dsql, PO_A)
    policy = _install_policy()

    as_caller(GALAXY_PM)
    assert _list()["statusCode"] == 200
    assert len(policy.calls) == 1
    assert _get(PO_A)["statusCode"] == 200
    assert len(policy.calls) == 3  # 1 + 2
    assert _list_rel(PO_A)["statusCode"] == 200
    assert len(policy.calls) == 5  # + 2
    assert _get_cancellation(c_a)["statusCode"] == 200
    assert len(policy.calls) == 7  # + 2

    # A denied record decision aborts after the gate + record pair.
    as_caller(PM_B)
    denied = _get(PO_A)
    assert denied["statusCode"] == 403
    assert len(policy.calls) == 9  # + 2, no third call
    assert all(
        call["action"]["actionId"] == "readProductOrderData" for call in policy.calls
    )


# --------------------------------------------------------------------------
# DSQL round-trip budget (design › Data model §3)
# --------------------------------------------------------------------------


def test_dsql_round_trip_budget_and_no_per_row_customer_lookup(
    as_caller: Any, dsql: Any
) -> None:
    """The NFR round-trip budget (design › Data model §3): a collection read is
    2 directory reads + count + page (4, ≤5 for a PM; 6 directory + 2 = 8 for a
    supervised PGM), single/relationships ≤8 (≤12 PGM), cancellation ≤8 (≤12
    PGM), empty-scope 2 directory reads and no order-store SQL, and collections
    never issue a per-row customer lookup."""
    _seed_scoped_layout(dsql)
    _seed_items_with_relationships(dsql, PO_A)
    c_a = _seed_cancellation(dsql, PO_A)
    _install_policy()
    per_row_lookup = (
        "SELECT customer_key FROM product_order_customer WHERE product_order_id = %s"
    )

    as_caller(GALAXY_PM)
    dsql.executed.clear()
    assert _list("limit=50")["statusCode"] == 200
    assert _directory_query_count(dsql) == 2
    assert len(dsql.executed) == 4
    assert len(dsql.executed) <= 5
    assert dsql.sql_for(per_row_lookup) == []
    count_statement, count_params = dsql.sql_for("SELECT COUNT(*) FROM product_order")[
        0
    ]
    assert count_params == ([CUSTOMER_A],)
    assert "EXISTS (SELECT 1 FROM product_order_customer c" in count_statement
    page_statement, page_params = dsql.sql_for("LIMIT %s OFFSET %s")[0]
    assert page_params == ([CUSTOMER_A], 50, 0)
    assert "EXISTS (SELECT 1 FROM product_order_customer c" in page_statement

    dsql.executed.clear()
    assert _get(PO_A)["statusCode"] == 200
    assert len(dsql.executed) == 8
    assert len(dsql.executed) <= 8
    assert _directory_query_count(dsql) == 2
    assert len(dsql.sql_for(per_row_lookup)) == 1

    dsql.executed.clear()
    assert _list_rel(PO_A)["statusCode"] == 200
    assert len(dsql.executed) == 8
    assert len(dsql.executed) <= 8
    assert _directory_query_count(dsql) == 2
    assert len(dsql.sql_for(per_row_lookup)) == 1

    dsql.executed.clear()
    assert _get_cancellation(c_a)["statusCode"] == 200
    assert len(dsql.executed) == 4
    assert len(dsql.executed) <= 8
    assert _directory_query_count(dsql) == 2
    assert len(dsql.sql_for(per_row_lookup)) == 1

    as_caller(PGM_1)
    dsql.executed.clear()
    assert _list("limit=50")["statusCode"] == 200
    assert _directory_query_count(dsql) == 6
    assert len(dsql.executed) == 8
    assert len(dsql.executed) <= 8
    assert dsql.sql_for(per_row_lookup) == []

    dsql.executed.clear()
    assert _get(PO_A)["statusCode"] == 200
    assert _directory_query_count(dsql) == 6
    assert len(dsql.executed) == 12
    assert len(dsql.executed) <= 12

    dsql.executed.clear()
    assert _list_rel(PO_A)["statusCode"] == 200
    assert _directory_query_count(dsql) == 6
    assert len(dsql.executed) == 12
    assert len(dsql.executed) <= 12

    dsql.executed.clear()
    assert _get_cancellation(c_a)["statusCode"] == 200
    assert _directory_query_count(dsql) == 6
    assert len(dsql.executed) == 8
    assert len(dsql.executed) <= 12

    # The empty-scope short-circuit: two directory reads, no order-store SQL.
    as_caller(PM_EMPTY)
    dsql.executed.clear()
    assert _list("limit=100")["statusCode"] == 200
    assert _directory_query_count(dsql) == 2
    assert len(dsql.executed) == 2
    assert _order_store_sql(dsql) == []


# --------------------------------------------------------------------------
# 503 injection per handler group (gate before load; item-only on_call=2)
# --------------------------------------------------------------------------

_GATE_GROUPS = [
    pytest.param("list", id="list"),
    pytest.param("single", id="single"),
    pytest.param("relationships", id="relationships"),
    pytest.param("cancellation", id="cancellation"),
]


def _gate_group_request(dsql: Any, group: str) -> dict[str, Any]:
    """Seed and issue one read of a handler group."""
    _seed_scoped_layout(dsql)
    if group == "list":
        return _list("limit=50")
    if group == "single":
        _seed_item(dsql, PO_A, item_key="1")
        return _get(PO_A)
    if group == "relationships":
        _seed_items_with_relationships(dsql, PO_A)
        return _list_rel(PO_A)
    cancellation_id = _seed_cancellation(dsql, PO_A)
    return _get_cancellation(cancellation_id)


@pytest.mark.parametrize("group", _GATE_GROUPS)
def test_gate_outage_is_503_before_load_for_every_read_group(
    as_caller: Any, dsql: Any, group: str
) -> None:
    """A gate outage fails closed: 503 PolicyServiceUnavailable with a
    ``request.unavailable`` audit row, one policy call, and no order-store SQL."""
    as_caller(GALAXY_PM)
    policy = _install_policy(raises=RuntimeError("VP timeout"))

    result = _gate_group_request(dsql, group)
    body = _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"] == {
        "entityType": "ProductOrderCollection",
        "entityId": "collection",
    }
    assert _order_store_sql(dsql) == []
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target="ProductOrderCollection",
        actor="galaxy-pm",
    )


_ITEM_GROUPS = [
    pytest.param("single", id="single"),
    pytest.param("relationships", id="relationships"),
    pytest.param("cancellation", id="cancellation"),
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
    _seed_scoped_layout(dsql)
    row = next(r for r in dsql.tables["product_order"] if r["id"] == PO_A)
    row["description"] = "secret-order-description"
    row["category"] = "enterprise-secret"
    row["external_id"] = "ext-secret"
    row["order_payload"]["externalId"] = [
        {
            "@type": "ExternalIdentifier",
            "owner": "cpq-simulator",
            "externalIdentifierType": "ProductOrder",
            "id": "secret-external-id",
        }
    ]
    log_forbidden = (*_secrets(), "secret-cancel-reason")
    if group == "single":
        _seed_item(dsql, PO_A, item_key="1", item_id="secret-item-id")
        return (
            _get(PO_A),
            f"ProductOrder:{PO_A}",
            (PO_A, *_secrets()),
            log_forbidden,
        )
    if group == "relationships":
        _it1, _it2, rel1, rel2 = _seed_items_with_relationships(
            dsql, PO_A, secret_item_id="secret-item-id"
        )
        return (
            _list_rel(PO_A),
            f"ProductOrder:{PO_A}",
            (PO_A, rel1, rel2, *_secrets()),
            log_forbidden,
        )
    cancellation_id = _seed_cancellation(dsql, PO_A, reason="secret-cancel-reason")
    return (
        _get_cancellation(cancellation_id),
        f"ProductOrder:{PO_A}",
        (PO_A, cancellation_id, "secret-cancel-reason", *_secrets()),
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
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert policy.calls[1]["resource"] == {
        "entityType": "ProductOrder",
        "entityId": PO_A,
    }
    for secret in response_forbidden:
        assert secret not in result["body"]
    assert "productOrderItem" not in body
    assert "relatedParty" not in body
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


@pytest.mark.parametrize("group", _GATE_GROUPS)
def test_directory_failure_inside_authorize_is_503_policy_unavailable_with_audit_row(
    as_caller: Any, dsql: Any, group: str
) -> None:
    """TM-02: the identity-directory read failing inside ``authorize()`` takes
    the fail-closed path — 0 VP calls, 503 PolicyServiceUnavailable, one
    ``request.unavailable`` audit row, and no order-store SQL."""
    as_caller(GALAXY_PM)
    policy = _install_policy()
    dsql._fail_on = "identity_customer_assignment"

    result = _gate_group_request(dsql, group)

    body = _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert policy.calls == []  # directory failure short-circuits before VP
    assert _order_store_sql(dsql) == []
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    _assert_audit_row(
        rows[0],
        action="request.unavailable",
        outcome="failed",
        target="ProductOrderCollection",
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
    assert _order_store_sql(dsql) == []
    assert _audit_rows(dsql) == []


def test_handler_side_scope_lookup_failure_is_503_policy_unavailable_no_audit_row(
    as_caller: Any,
    dsql: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """TM-02: a handler-side ``order_scope.customer_scope_for_reads`` failure
    maps to 503 PolicyServiceUnavailable with no audit row (the failing
    directory holds the audit table), after the gate allowed; the refusal is
    logged with the correlation id and no customer keys."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("directory unavailable")

    monkeypatch.setattr("galaxy_common.order_scope.customer_scope", fail)

    correlation_filter = CorrelationFilter()
    caplog.handler.addFilter(correlation_filter)
    try:
        with caplog.at_level(logging.WARNING, logger="galaxy_common.order_scope"):
            result = _list("limit=100", headers={"X-Correlation-Id": "corr-scope-fail"})
    finally:
        caplog.handler.removeFilter(correlation_filter)

    body = _assert_error(result, 503, reason="PolicyServiceUnavailable")
    assert body["status"] == "503"
    assert _head(result)["x-correlation-id"] == "corr-scope-fail"
    assert len(policy.calls) == 1
    assert policy.calls[0]["resource"]["entityType"] == "ProductOrderCollection"
    assert _order_store_sql(dsql) == []
    assert _audit_rows(dsql) == []

    records = [r for r in caplog.records if r.name == "galaxy_common.order_scope"]
    assert len(records) == 1
    attrs = _custom_log_attrs(records[0])
    assert attrs["action"] == "customer_scope_for_reads"
    assert attrs["correlation_id"] == "corr-scope-fail"
    assert set(attrs) <= {"action", "correlation_id"}
    text = _record_text(records[0])
    for secret in _secrets():
        assert secret not in text


def test_gate_deny_audit_write_failure_is_contained_500_while_denied(
    as_caller: Any, dsql: Any
) -> None:
    """TM-02 / TM-05: a gate deny whose audit write fails returns the contained
    generic 500 (never the refusal's 403/200) with no order data, no audit row
    and no order-store SQL; the request stays denied."""
    _seed_scoped_layout(dsql)
    as_caller(GALAXY_PM)
    policy = _install_policy(deny_gate=True)
    dsql._fail_on = "INSERT INTO identity_audit_entry"

    result = _list("limit=50")

    body = _assert_error(result, 500, status_field=False)
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"
    assert PO_A not in result["body"]
    assert CUSTOMER_A not in result["body"]
    assert "productOrder" not in result["body"]
    assert _order_store_sql(dsql) == []
    assert _audit_rows(dsql) == []
    assert len(policy.calls) == 1


def test_item_deny_audit_write_failure_is_contained_500_while_denied(
    as_caller: Any, dsql: Any
) -> None:
    """TM-02 / TM-05: an item deny whose audit write fails returns the contained
    generic 500 with the loaded order rows discarded (no data), 2 policy calls
    and no audit row; the request stays denied."""
    _seed_scoped_layout(dsql)
    _seed_item(dsql, PO_A, item_key="1", item_id="secret-item-id")
    row = next(r for r in dsql.tables["product_order"] if r["id"] == PO_A)
    row["description"] = "secret-order-description"
    as_caller(PM_B)
    policy = _install_policy()
    dsql._fail_on = "INSERT INTO identity_audit_entry"

    result = _get(PO_A)

    body = _assert_error(result, 500, status_field=False)
    assert body["code"] == "500"
    assert body["reason"] == "InternalServerError"
    assert body["message"] == "Internal service error"
    assert PO_A not in result["body"]
    assert CUSTOMER_A not in result["body"]
    assert "secret-order-description" not in result["body"]
    assert "secret-item-id" not in result["body"]
    assert _audit_rows(dsql) == []
    assert len(policy.calls) == 2


_ORDER_STORE_GROUPS = [
    pytest.param("list", "FROM product_order WHERE", id="list"),
    pytest.param("single", "FROM product_order WHERE id = %s", id="single"),
    pytest.param(
        "relationships", "FROM product_order WHERE id = %s", id="relationships"
    ),
    pytest.param(
        "cancellation",
        "FROM product_order_cancellation WHERE id = %s",
        id="cancellation",
    ),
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
    _seed_scoped_layout(dsql)
    cancellation_id = ""
    if group == "single":
        _seed_item(dsql, PO_A, item_key="1")
    elif group == "relationships":
        _seed_items_with_relationships(dsql, PO_A)
    elif group == "cancellation":
        cancellation_id = _seed_cancellation(dsql, PO_A)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    original = dsql.execute

    def execute(sql: str, params: Any = None) -> Any:
        if fragment in sql:
            dsql.executed.append((sql, params))
            raise psycopg.OperationalError("connection lost")
        return original(sql, params)

    monkeypatch.setattr(dsql, "execute", execute)

    if group == "list":
        result = _list("limit=50")
    elif group == "single":
        result = _get(PO_A)
    elif group == "relationships":
        result = _list_rel(PO_A)
    else:
        result = _get_cancellation(cancellation_id)

    body = _assert_error(result, 503, reason="ServiceUnavailable")
    assert body["status"] == "503"
    assert PO_A not in result["body"]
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
    _seed_scoped_layout(dsql)
    _seed_items_with_relationships(dsql, PO_A, secret_item_id="secret-item-id")
    row = next(r for r in dsql.tables["product_order"] if r["id"] == PO_A)
    row["description"] = "secret-order-description"
    row["category"] = "enterprise-secret"
    row["external_id"] = "ext-secret"
    row["order_payload"]["externalId"] = [
        {
            "@type": "ExternalIdentifier",
            "owner": "cpq-simulator",
            "externalIdentifierType": "ProductOrder",
            "id": "secret-external-id",
        }
    ]
    c_a = _seed_cancellation(dsql, PO_A, reason="secret-cancel-reason")
    _install_policy()

    as_caller(PM_B)
    header = {"X-Correlation-Id": "corr-refusal-403"}
    single = _get(PO_A, headers=header)
    _assert_error(single, 403, reason="Forbidden")
    assert _head(single)["x-correlation-id"] == "corr-refusal-403"
    assert PO_A not in single["body"]
    for secret in _secrets():
        assert secret not in single["body"]

    relationships = _list_rel(PO_A, headers={"X-Correlation-Id": "corr-refusal-rel"})
    _assert_error(relationships, 403, reason="Forbidden")
    assert _head(relationships)["x-correlation-id"] == "corr-refusal-rel"
    assert PO_A not in relationships["body"]
    for secret in _secrets():
        assert secret not in relationships["body"]

    cancelled = _get_cancellation(c_a, headers={"X-Correlation-Id": "corr-refusal-c"})
    _assert_error(cancelled, 403, reason="Forbidden")
    assert _head(cancelled)["x-correlation-id"] == "corr-refusal-c"
    assert c_a not in cancelled["body"]
    assert PO_A not in cancelled["body"]
    assert "secret-cancel-reason" not in cancelled["body"]
    for secret in _secrets():
        assert secret not in cancelled["body"]

    as_caller(GALAXY_PM)
    no_customer = _get(PO_N, headers={"X-Correlation-Id": "corr-refusal-n"})
    _assert_error(no_customer, 403, reason="Forbidden")
    assert _head(no_customer)["x-correlation-id"] == "corr-refusal-n"
    assert PO_N not in no_customer["body"]
    assert CUSTOMER_A not in no_customer["body"]
    for secret in _secrets():
        assert secret not in no_customer["body"]

    outage_policy = _install_policy(raises=RuntimeError("VP timeout"))
    outage = _list(headers={"X-Correlation-Id": "corr-refusal-503"})
    outage_body = _assert_error(outage, 503, reason="PolicyServiceUnavailable")
    assert _head(outage)["x-correlation-id"] == "corr-refusal-503"
    assert len(outage_policy.calls) == 1
    for secret in (*_secrets(), "secret-cancel-reason"):
        assert secret not in outage["body"]
    assert "productOrder" not in outage_body

    rows = _audit_rows(dsql)
    assert len(rows) == 5
    assert [row["correlation_id"] for row in rows] == [
        "corr-refusal-403",
        "corr-refusal-rel",
        "corr-refusal-c",
        "corr-refusal-n",
        "corr-refusal-503",
    ]
    expected = [
        ("request.denied", "denied", f"ProductOrder:{PO_A}", "pm-b"),
        ("request.denied", "denied", f"ProductOrder:{PO_A}", "pm-b"),
        ("request.denied", "denied", f"ProductOrder:{PO_A}", "pm-b"),
        ("request.denied", "denied", f"ProductOrder:{PO_N}", "galaxy-pm"),
        ("request.unavailable", "failed", "ProductOrderCollection", "galaxy-pm"),
    ]
    for row, (action, outcome, target, actor) in zip(rows, expected, strict=True):
        _assert_audit_row(
            row, action=action, outcome=outcome, target=target, actor=actor
        )


def test_refusal_logs_carry_action_target_principal_and_never_order_data(
    as_caller: Any, dsql: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Refusal logs carry only action, target, principal (plus the platform's
    correlation id) and never order payload, items, relatedParty, customer keys
    or external ids; the correlation id is echoed on the response and written
    to the audit row."""
    _seed_scoped_layout(dsql)
    _seed_items_with_relationships(dsql, PO_A, secret_item_id="secret-item-id")
    row = next(r for r in dsql.tables["product_order"] if r["id"] == PO_A)
    row["description"] = "secret-order-description"
    row["category"] = "enterprise-secret"
    row["external_id"] = "ext-secret"
    row["order_payload"]["externalId"] = [
        {
            "@type": "ExternalIdentifier",
            "owner": "cpq-simulator",
            "externalIdentifierType": "ProductOrder",
            "id": "secret-external-id",
        }
    ]
    _install_policy()

    correlation_filter = CorrelationFilter()
    caplog.handler.addFilter(correlation_filter)
    try:
        as_caller(PM_B)
        with caplog.at_level(logging.WARNING, logger="galaxy_common.policy"):
            denied = _get(PO_A, headers={"X-Correlation-Id": "corr-log-403"})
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
        assert attrs["action"] == "readProductOrderData"
        assert attrs["target"] == f"ProductOrder:{PO_A}"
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
        target=f"ProductOrder:{PO_A}",
        actor="pm-b",
    )
    assert rows[0]["correlation_id"] == "corr-log-403"

    # The collection gate denial log has the same shape.
    caplog.clear()
    caplog.handler.addFilter(correlation_filter)
    try:
        _install_policy(deny_gate=True)
        as_caller(GALAXY_PM)
        with caplog.at_level(logging.WARNING, logger="galaxy_common.policy"):
            denied_list = _list(headers={"X-Correlation-Id": "corr-log-gate"})
        _assert_error(denied_list, 403, reason="Forbidden")
        assert _head(denied_list)["x-correlation-id"] == "corr-log-gate"
        gate_denials = [
            record
            for record in caplog.records
            if record.name == "galaxy_common.policy"
            and record.getMessage() == "authorization denied"
        ]
        assert len(gate_denials) == 1
        attrs = _custom_log_attrs(gate_denials[0])
        assert attrs["action"] == "readProductOrderData"
        assert attrs["target"] == "ProductOrderCollection"
        assert attrs["principal"] == "galaxy-pm"
        assert attrs["correlation_id"] == "corr-log-gate"
        assert set(attrs) <= {"action", "target", "principal", "correlation_id"}
        text = _record_text(gate_denials[0])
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
        target="ProductOrderCollection",
        actor="galaxy-pm",
    )
    assert rows[1]["correlation_id"] == "corr-log-gate"


def test_outage_logs_carry_action_target_and_correlation_and_no_order_data(
    as_caller: Any, dsql: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Outage logs (gate and item-only) carry action and target with the
    correlation id (echoed and audited) and never order payload, items,
    relatedParty, customer keys or external ids."""
    _seed_scoped_layout(dsql)
    _seed_item(dsql, PO_A, item_key="1", item_id="secret-item-id")
    row = next(r for r in dsql.tables["product_order"] if r["id"] == PO_A)
    row["description"] = "secret-order-description"
    row["category"] = "enterprise-secret"
    row["external_id"] = "ext-secret"
    row["order_payload"]["externalId"] = [
        {
            "@type": "ExternalIdentifier",
            "owner": "cpq-simulator",
            "externalIdentifierType": "ProductOrder",
            "id": "secret-external-id",
        }
    ]
    _install_policy(fail_on_call=2)

    correlation_filter = CorrelationFilter()
    caplog.handler.addFilter(correlation_filter)
    try:
        as_caller(GALAXY_PM)
        with caplog.at_level(logging.WARNING, logger="galaxy_common.policy"):
            result = _get(PO_A, headers={"X-Correlation-Id": "corr-log-503"})
        _assert_error(result, 503, reason="PolicyServiceUnavailable")
        assert _head(result)["x-correlation-id"] == "corr-log-503"
        unavailable = [
            record
            for record in caplog.records
            if record.name == "galaxy_common.policy"
            and record.getMessage()
            == "authorization decision unavailable; failing closed"
        ]
        assert len(unavailable) == 1
        attrs = _custom_log_attrs(unavailable[0])
        assert attrs["action"] == "readProductOrderData"
        assert attrs["target"] == f"ProductOrder:{PO_A}"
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
        target=f"ProductOrder:{PO_A}",
        actor="galaxy-pm",
    )
    assert rows[0]["correlation_id"] == "corr-log-503"


def test_success_reads_write_no_audit_row(as_caller: Any, dsql: Any) -> None:
    """Success reads write no audit row (only denials and 503s are audited)."""
    _seed_scoped_layout(dsql)
    _seed_items_with_relationships(dsql, PO_A)
    c_a = _seed_cancellation(dsql, PO_A)
    as_caller(GALAXY_PM)
    policy = _install_policy()

    assert _list()["statusCode"] == 200
    assert _get(PO_A)["statusCode"] == 200
    assert _list_rel(PO_A)["statusCode"] == 200
    assert _get_cancellation(c_a)["statusCode"] == 200

    assert len(policy.calls) == 7  # 1 + 2 + 2 + 2
    assert _audit_rows(dsql) == []
