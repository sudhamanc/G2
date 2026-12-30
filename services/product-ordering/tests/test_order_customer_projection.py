"""Unit tests for PATCH ``relatedParty`` order-customer projection maintenance
(task 2.4; ADR-0049; design › Data model §2 PATCH point; threat-model T-6,
T-20, T-25, TM-01).

Driven through the router with the in-memory DSQL — no AWS. The projection is
the read-scope source: a revision inherits the supplemented order's current
effective keys iff its stored ``order_payload`` carries no customer reference
of its own (``validation.customer_party_ids(payload) == []``), regardless of
its current row count. Every PATCH runs in one transaction, so order content
and projection commit or roll back together; a non-``relatedParty`` PATCH
issues no projection query.

Handler-level 200/403 read assertions for these rows belong to the read
handler tasks (3.1/3.3/3.4, 8.3); here visibility is asserted through the same
predicate the scoped collection read uses (``repository.list_orders`` with
``customer_scope``) and the projection rows themselves.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from product_ordering_principals import ORDER_OPERATIONS

from product_ordering import repository, router

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _customer_parties(*customer_ids: str) -> list[dict[str, Any]]:
    return [
        {"role": "customer", "partyOrPartyRole": {"id": customer_id}}
        for customer_id in customer_ids
    ]


def _seed_order(
    dsql: Any,
    *,
    state: str = "inProgress",
    created_at: str = "2026-12-06T18:00:00+00:00",
    related_party: list[dict[str, Any]] | None = None,
) -> str:
    order_id = str(uuid.uuid4())
    payload: dict[str, Any] = {"@type": "ProductOrder"}
    if related_party is not None:
        payload["relatedParty"] = related_party
    row: dict[str, Any] = {
        "id": order_id,
        "external_id": None,
        "state": state,
        "category": None,
        "description": None,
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
    dsql.seed("product_order", [row])
    return order_id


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


def _projection_rows(dsql: Any, order_id: str) -> list[tuple[str, bool]]:
    return sorted(
        (str(row["customer_key"]), bool(row["inherited"]))
        for row in dsql.tables.get("product_order_customer", [])
        if str(row["product_order_id"]) == order_id
    )


def _scoped_ids(dsql: Any, customer_key: str) -> list[str]:
    """The ids a customer-scoped caller assigned to ``customer_key`` sees.

    Uses the exact scoped collection predicate the read handler calls
    (``repository.list_orders(..., customer_scope=[...])``).
    """
    _total, orders = repository.list_orders(
        dsql,
        state=None,
        offset=0,
        limit=1000,
        customer_scope=[customer_key],
    )
    return [str(order["id"]) for order in orders]


def _patch(order_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method="PATCH",
            path=f"{COLLECTION}/{order_id}",
            headers={"Content-Type": "application/merge-patch+json"},
            body=patch,
        ),
        None,
    )


# ==========================================================================
# PATCH relatedParty replaces / clears the order's own rows
# ==========================================================================


def test_patch_related_party_replaces_own_rows(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, related_party=_customer_parties("customer-a"))
    dsql.seed_order_customer(order_id, "customer-a", inherited=False)
    result = _patch(order_id, {"relatedParty": _customer_parties("customer-b")})
    assert result["statusCode"] == 200
    assert _projection_rows(dsql, order_id) == [("customer-b", False)]
    assert order_id in _scoped_ids(dsql, "customer-b")
    assert order_id not in _scoped_ids(dsql, "customer-a")
    # The body reflects the patched relatedParty.
    assert _body(result)["relatedParty"] == _customer_parties("customer-b")


def test_patch_related_party_dedupes_and_ignores_non_customer_entries(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, related_party=_customer_parties("customer-a"))
    dsql.seed_order_customer(order_id, "customer-a", inherited=False)
    patch = [
        {"role": "customer", "partyOrPartyRole": {"id": "customer-b"}},
        {"role": "technical", "partyOrPartyRole": {"id": "party-tech"}},
        {"role": "customer", "partyOrPartyRole": {"id": "customer-b"}},
    ]
    result = _patch(order_id, {"relatedParty": patch})
    assert result["statusCode"] == 200
    assert _projection_rows(dsql, order_id) == [("customer-b", False)]


def test_patch_related_party_empty_on_plain_order_clears_rows(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, related_party=_customer_parties("customer-a"))
    dsql.seed_order_customer(order_id, "customer-a", inherited=False)
    result = _patch(order_id, {"relatedParty": []})
    assert result["statusCode"] == 200
    assert _projection_rows(dsql, order_id) == []
    assert order_id not in _scoped_ids(dsql, "customer-a")
    assert order_id not in _scoped_ids(dsql, "customer-b")


def test_patch_without_related_party_leaves_projection_untouched(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    parent = _seed_order(dsql, related_party=_customer_parties("customer-a"))
    revision = _seed_order(dsql)
    _seed_revision(dsql, original_order_id=parent, revision_order_id=revision)
    dsql.seed_order_customer(parent, "customer-a", inherited=False)
    dsql.seed_order_customer(revision, "customer-a", inherited=True)
    before = dsql.tables.get("product_order_customer", [])
    result = _patch(parent, {"description": "new description"})
    assert result["statusCode"] == 200
    assert dsql.tables.get("product_order_customer", []) == before
    assert _projection_rows(dsql, parent) == [("customer-a", False)]
    assert _projection_rows(dsql, revision) == [("customer-a", True)]
    assert dsql.sql_for("product_order_customer") == []


# ==========================================================================
# TM-01 (a) — no-customer parent + zero-row transaction revision
# ==========================================================================


def test_tm01_zero_row_revision_of_no_customer_order_is_recopied_on_parent_patch(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    parent = _seed_order(dsql)
    revision = _seed_order(dsql)
    _seed_revision(dsql, original_order_id=parent, revision_order_id=revision)
    # Both start with zero projection rows (no customer reference anywhere).
    assert _projection_rows(dsql, parent) == []
    assert _projection_rows(dsql, revision) == []
    assert revision not in _scoped_ids(dsql, "customer-a")
    assert revision not in _scoped_ids(dsql, "customer-b")

    result = _patch(parent, {"relatedParty": _customer_parties("customer-b")})
    assert result["statusCode"] == 200
    assert _projection_rows(dsql, parent) == [("customer-b", False)]
    assert _projection_rows(dsql, revision) == [("customer-b", True)]
    assert repository.list_order_customers(dsql, revision) == ["customer-b"]
    # Readable/counted for the customer-b caller, absent for customer-a.
    assert parent in _scoped_ids(dsql, "customer-b")
    assert revision in _scoped_ids(dsql, "customer-b")
    assert parent not in _scoped_ids(dsql, "customer-a")
    assert revision not in _scoped_ids(dsql, "customer-a")


# ==========================================================================
# TM-01 (b) — five-hop zero-row chain recopied without a depth cap
# ==========================================================================


def test_tm01_five_hop_zero_row_chain_is_recopied_without_depth_cap(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    chain = [_seed_order(dsql) for _ in range(6)]
    for index in range(5):
        _seed_revision(
            dsql,
            original_order_id=chain[index],
            revision_order_id=chain[index + 1],
            created_at=f"2026-12-06T18:00:{index + 1:02d}+00:00",
        )
    assert all(_projection_rows(dsql, order_id) == [] for order_id in chain)

    result = _patch(chain[0], {"relatedParty": _customer_parties("customer-b")})
    assert result["statusCode"] == 200
    assert _projection_rows(dsql, chain[0]) == [("customer-b", False)]
    for order_id in chain[1:]:
        assert _projection_rows(dsql, order_id) == [("customer-b", True)]
    # Every hop is counted for customer-b and hidden from customer-a.
    visible_b = _scoped_ids(dsql, "customer-b")
    visible_a = _scoped_ids(dsql, "customer-a")
    for order_id in chain:
        assert order_id in visible_b
        assert order_id not in visible_a
    # Each visited revision's payload is read exactly once (visited set).
    payload_reads = dsql.sql_for("SELECT order_payload FROM product_order")
    assert len(payload_reads) == 5


# ==========================================================================
# TM-01 (c) — clearing the parent's refs clears every inheriting descendant
# ==========================================================================


@pytest.mark.parametrize(
    "cleared",
    [
        [],
        [{"role": "technical", "partyOrPartyRole": {"id": "party-tech"}}],
    ],
)
def test_tm01_clearing_parent_refs_clears_inheriting_descendants(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, cleared: list[dict[str, Any]]
) -> None:
    as_caller(ORDER_OPERATIONS)
    parent = _seed_order(dsql, related_party=_customer_parties("customer-a"))
    child = _seed_order(dsql)
    grandchild = _seed_order(dsql)
    zero_row_descendant = _seed_order(dsql)
    _seed_revision(dsql, original_order_id=parent, revision_order_id=child)
    _seed_revision(dsql, original_order_id=child, revision_order_id=grandchild)
    _seed_revision(
        dsql,
        original_order_id=grandchild,
        revision_order_id=zero_row_descendant,
        created_at="2026-12-06T18:00:03+00:00",
    )
    dsql.seed_order_customer(parent, "customer-a", inherited=False)
    dsql.seed_order_customer(child, "customer-a", inherited=True)
    dsql.seed_order_customer(grandchild, "customer-a", inherited=True)
    # zero_row_descendant starts with zero rows.

    result = _patch(parent, {"relatedParty": cleared})
    assert result["statusCode"] == 200
    for order_id in (parent, child, grandchild, zero_row_descendant):
        assert _projection_rows(dsql, order_id) == []
    assert _scoped_ids(dsql, "customer-a") == []
    assert _scoped_ids(dsql, "customer-b") == []


# ==========================================================================
# TM-01 (d) — an own-reference revision stops propagation
# ==========================================================================


def test_tm01_own_reference_revision_stops_propagation(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    parent = _seed_order(dsql, related_party=_customer_parties("customer-a"))
    inheriting = _seed_order(dsql)
    own_refs = _seed_order(dsql, related_party=_customer_parties("customer-b"))
    inheriting_from_own = _seed_order(dsql)
    _seed_revision(dsql, original_order_id=parent, revision_order_id=inheriting)
    _seed_revision(dsql, original_order_id=inheriting, revision_order_id=own_refs)
    _seed_revision(
        dsql,
        original_order_id=own_refs,
        revision_order_id=inheriting_from_own,
        created_at="2026-12-06T18:00:03+00:00",
    )
    dsql.seed_order_customer(parent, "customer-a", inherited=False)
    dsql.seed_order_customer(inheriting, "customer-a", inherited=True)
    dsql.seed_order_customer(own_refs, "customer-b", inherited=False)
    dsql.seed_order_customer(inheriting_from_own, "customer-b", inherited=True)

    result = _patch(parent, {"relatedParty": _customer_parties("customer-z")})
    assert result["statusCode"] == 200
    assert _projection_rows(dsql, parent) == [("customer-z", False)]
    assert _projection_rows(dsql, inheriting) == [("customer-z", True)]
    # The own-reference revision and its inheriting descendant are untouched.
    assert _projection_rows(dsql, own_refs) == [("customer-b", False)]
    assert _projection_rows(dsql, inheriting_from_own) == [("customer-b", True)]
    visible_z = _scoped_ids(dsql, "customer-z")
    assert parent in visible_z
    assert inheriting in visible_z
    assert own_refs not in visible_z
    assert inheriting_from_own not in visible_z
    visible_b = _scoped_ids(dsql, "customer-b")
    assert own_refs in visible_b
    assert inheriting_from_own in visible_b


# ==========================================================================
# TM-01 (e) — a seeded revision cycle terminates via the visited set
# ==========================================================================


def test_tm01_seeded_revision_cycle_terminates(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    order_a = _seed_order(dsql)
    order_b = _seed_order(dsql)
    # Both directions: b revises a and a revises b (a seeded cycle).
    _seed_revision(dsql, original_order_id=order_a, revision_order_id=order_b)
    _seed_revision(
        dsql,
        original_order_id=order_b,
        revision_order_id=order_a,
        created_at="2026-12-06T18:00:02+00:00",
    )

    result = _patch(order_a, {"relatedParty": _customer_parties("customer-b")})
    assert result["statusCode"] == 200
    # order_a is itself a revision (of order_b) -> owns its rows; the walk
    # visits order_b once and stops when it reaches the visited root.
    assert _projection_rows(dsql, order_a) == [("customer-b", False)]
    assert _projection_rows(dsql, order_b) == [("customer-b", True)]
    # The root is never re-visited, so its payload is never loaded again.
    assert len(dsql.sql_for("SELECT order_payload FROM product_order")) == 1


# ==========================================================================
# Revision reverts to the supplemented order's rows; own-ref revision patches
# recopy its own inheriting descendants
# ==========================================================================


def test_patch_revision_losing_own_refs_reverts_to_supplemented_order_rows(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    original = _seed_order(dsql, related_party=_customer_parties("customer-a"))
    revision = _seed_order(dsql, related_party=_customer_parties("customer-b"))
    inheriting_child = _seed_order(dsql)
    _seed_revision(dsql, original_order_id=original, revision_order_id=revision)
    _seed_revision(
        dsql,
        original_order_id=revision,
        revision_order_id=inheriting_child,
    )
    dsql.seed_order_customer(original, "customer-a", inherited=False)
    dsql.seed_order_customer(revision, "customer-b", inherited=False)
    dsql.seed_order_customer(inheriting_child, "customer-b", inherited=True)

    result = _patch(revision, {"relatedParty": []})
    assert result["statusCode"] == 200
    # The revision reverts to a copy of the supplemented order's current rows.
    assert _projection_rows(dsql, revision) == [("customer-a", True)]
    # Its inheriting descendant follows the revision's new effective keys.
    assert _projection_rows(dsql, inheriting_child) == [("customer-a", True)]
    assert _projection_rows(dsql, original) == [("customer-a", False)]
    visible_a = _scoped_ids(dsql, "customer-a")
    assert revision in visible_a
    assert inheriting_child in visible_a
    assert revision not in _scoped_ids(dsql, "customer-b")


def test_patch_revision_with_own_refs_recopies_its_inheriting_descendants(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    original = _seed_order(dsql, related_party=_customer_parties("customer-a"))
    revision = _seed_order(dsql, related_party=_customer_parties("customer-b"))
    child = _seed_order(dsql)
    _seed_revision(dsql, original_order_id=original, revision_order_id=revision)
    _seed_revision(dsql, original_order_id=revision, revision_order_id=child)
    dsql.seed_order_customer(original, "customer-a", inherited=False)
    dsql.seed_order_customer(revision, "customer-b", inherited=False)
    dsql.seed_order_customer(child, "customer-b", inherited=True)

    result = _patch(revision, {"relatedParty": _customer_parties("customer-c")})
    assert result["statusCode"] == 200
    assert _projection_rows(dsql, original) == [("customer-a", False)]
    assert _projection_rows(dsql, revision) == [("customer-c", False)]
    assert _projection_rows(dsql, child) == [("customer-c", True)]


# ==========================================================================
# Rollback: order content and projection roll back together (T-25)
# ==========================================================================


def test_patch_projection_rolls_back_with_transaction(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    parent = _seed_order(dsql)
    revision = _seed_order(dsql)
    _seed_revision(dsql, original_order_id=parent, revision_order_id=revision)
    dsql._fail_on = "INSERT INTO audit_record"
    try:
        result = _patch(parent, {"relatedParty": _customer_parties("customer-b")})
    finally:
        dsql._fail_on = None
    assert result["statusCode"] == 500
    assert _projection_rows(dsql, parent) == []
    assert _projection_rows(dsql, revision) == []
    assert _scoped_ids(dsql, "customer-b") == []
    # Order content rolled back too (no relatedParty persisted).
    row = next(
        row for row in dsql.tables.get("product_order", []) if row["id"] == parent
    )
    assert "relatedParty" not in row["order_payload"]
