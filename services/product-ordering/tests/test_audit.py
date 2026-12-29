"""Unit tests for the product-ordering entity audit trail (add-entity-audit-
trail, group 4 — tasks 4.2–4.4).

Covers the task verify scenarios + the spec scenarios:

* **4.2** — intake ``create`` entries (sync + async; the async actor is the
  configured intake system), the replay no-duplicate leg, and the intake
  ``reject`` entry (reason + validating actor; 503 produces none) — plus the
  RC-AUD-1 regression pin: a replayed sync REJECTION folds into one entry
  (the conditional-INSERT fold, m-2139 ruling), while a genuinely different
  rejection (different ``reasonCode``) is still recorded.
* **4.3** — the order-level ``update`` entry (changed-field old/new; an empty
  merge-patch writes none — RC-AUD-2), the per-item revision ``update`` entry
  (m-2088 ruling: the date rides the ``requestedCompletionDate``
  ``productCharacteristic``; empty diff → no entry; added items ride the
  generic ``create``), the cancellation ``stateChange`` entries, and PII
  redaction (both sides ``[redacted]`` via the shared 3.1 library).
* **4.4** — the read surface: filters, paging, newest-first, the
  ``viewProductOrderData`` authorization gate (403, zero entries), the entity
  existence check (404, incl. the reject-only order found by ``externalId``),
  the ``fields=`` allow-list and the router-side TMF 405 on every write method.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from conftest import ACTIVE_VERSION_ID
from galaxy_common.testing import make_api_event
from product_ordering_principals import ORDER_OPERATIONS

from product_ordering import (
    accept,
    audit,
    cancellation,
    orders,
    router,
)

BASE = "/tmf-api/productOrderingManagement/v5"
AUDIT_TABLE = "audit_record"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def _create_body(
    *,
    external_id: str | None = "ext-1",
    spec_id: str = ACTIVE_VERSION_ID,
    **overrides: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "@type": "ProductOrder",
        "category": "enterprise",
        "productOrderItem": [
            {
                "id": "item-1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": spec_id,
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 100}
                    ],
                },
            }
        ],
    }
    if external_id is not None:
        body["externalId"] = [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ]
    body.update(overrides)
    return body


@pytest.fixture(autouse=True)
def _authorized(as_caller: Any, vp: Any) -> None:
    as_caller(ORDER_OPERATIONS)


# ==========================================================================
# 4.2 — intake create + reject entries
# ==========================================================================


def test_async_order_records_the_submitting_system(
    dsql: Any, catalog: Any, publisher: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spec scenario "An async order records the submitting system": the async
    entry records actor ``cpq-sim`` of type ``system`` (the configured intake
    identity), with the correlation id of the accepted message — one ``create``
    entry for the order + one per item."""
    monkeypatch.setenv("GALAXY_ASYNC_INTAKE_SYSTEM_ID", "cpq-sim")
    result = accept.accept_async(
        _create_body(external_id="po-2002"),
        external_id_attribute="po-2002",
        correlation_id="corr-async-1",
    )
    assert result.outcome == "accepted"
    rows = _audit_rows(dsql)
    order_rows = [r for r in rows if r["entity_type"] == "productOrder"]
    item_rows = [r for r in rows if r["entity_type"] == "productOrderItem"]
    assert len(order_rows) == 1
    assert order_rows[0]["action"] == "create"
    assert order_rows[0]["entity_id"] == "po-2002"
    assert order_rows[0]["actor_id"] == "cpq-sim"
    assert order_rows[0]["actor_type"] == "system"
    assert order_rows[0]["correlation_id"] == "corr-async-1"
    assert order_rows[0]["order_id"] == result.order_id
    assert len(item_rows) == 1
    assert item_rows[0]["action"] == "create"
    assert item_rows[0]["entity_id"] == "item-1"
    assert item_rows[0]["new_values"]["action"] == "add"
    assert item_rows[0]["new_values"]["quantity"] is None


def test_sync_create_records_the_verified_caller(
    dsql: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """The sync entry records the verified caller (human) as the actor."""
    result = accept.create_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder",
            headers={"Idempotency-Key": "key-1"},
            body=_create_body(external_id="po-1001"),
        ),
        None,
    )
    assert result["statusCode"] == 201
    rows = [r for r in _audit_rows(dsql) if r["entity_type"] == "productOrder"]
    assert len(rows) == 1
    assert rows[0]["action"] == "create"
    assert rows[0]["actor_id"] == ORDER_OPERATIONS.subject
    assert rows[0]["actor_type"] == "human"


def test_replayed_submission_does_not_duplicate_the_entry(
    dsql: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "A replayed submission does not duplicate the entry": the
    same ``Idempotency-Key`` → the original result, exactly one ``create``."""
    event = make_api_event(
        method="POST",
        path=f"{BASE}/productOrder",
        headers={"Idempotency-Key": "key-dup"},
        body=_create_body(external_id="po-1001"),
    )
    first = accept.create_handler(event, None)
    second = accept.create_handler(event, None)
    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    assert _body(second) == _body(first)
    assert (
        len([r for r in _audit_rows(dsql) if r["action"] == "create"]) == 2
    )  # order + item


def test_rejected_order_records_its_reason(
    dsql: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "A rejected order records its reason": a catalog rejection
    (unpublished version) writes ONE ``reject`` entry carrying the reason + the
    validating actor; the order is never stored."""
    result = accept.create_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder",
            headers={"Idempotency-Key": "key-reject"},
            body=_create_body(external_id="po-3003", spec_id="unpublished-version"),
        ),
        None,
    )
    assert result["statusCode"] == 400
    rows = [r for r in _audit_rows(dsql) if r["action"] == "reject"]
    assert len(rows) == 1
    assert rows[0]["entity_type"] == "productOrder"
    assert rows[0]["entity_id"] == "po-3003"
    assert rows[0]["context"]["reasonCode"] == "InvalidInput"
    assert rows[0]["actor_id"] == ORDER_OPERATIONS.subject
    assert rows[0]["actor_type"] == "human"
    # No order was stored (no create entry).
    assert [r for r in _audit_rows(dsql) if r["action"] == "create"] == []


def test_catalog_unavailable_503_produces_no_reject_entry(
    dsql: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """503s (catalog unavailable) are NOT rejections — retryable, nothing
    stored, no entry."""
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    catalog.raises = TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, message="catalog unavailable"
    )
    result = accept.create_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder",
            headers={"Idempotency-Key": "key-503"},
            body=_create_body(external_id="po-4004"),
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _audit_rows(dsql) == []


def test_replayed_rejection_folds_into_one_entry(
    dsql: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """RC-AUD-1 regression pin (m-2139 ruling): a replayed SYNC rejection —
    same ``Idempotency-Key``, same rejected payload — folds into the FIRST
    ``reject`` entry: exactly ONE row. The idempotency store does NOT protect
    this path (ICA-03 deletes the record on exception, so the replay
    re-enters and is rejected again); the reject entry's conditional-INSERT
    fold on ``(entity_id, action='reject', context->>'reasonCode')`` is what
    keeps the spec's once-only MUST holding (design D4)."""
    event = make_api_event(
        method="POST",
        path=f"{BASE}/productOrder",
        headers={"Idempotency-Key": "key-reject-replay"},
        body=_create_body(external_id="po-3003", spec_id="unpublished-version"),
    )
    first = accept.create_handler(event, None)
    second = accept.create_handler(event, None)
    assert first["statusCode"] == 400
    assert second["statusCode"] == 400
    rows = [r for r in _audit_rows(dsql) if r["action"] == "reject"]
    assert len(rows) == 1  # the replay folded into the first entry
    assert rows[0]["entity_id"] == "po-3003"
    assert rows[0]["context"]["reasonCode"] == "InvalidInput"
    # The order was never stored on either pass.
    assert [r for r in _audit_rows(dsql) if r["action"] == "create"] == []


def test_different_reason_rejection_is_still_recorded(
    dsql: Any,
    catalog: Any,
    publisher: Any,
    moto_table: Any,
    installed_base: Any,
) -> None:
    """The RC-AUD-1 fold is reason-scoped, not entity-scoped: a genuinely
    different rejection (different ``reasonCode``) for the same entity IS
    recorded — "every rejection with its reason" stays honored. First a
    catalog rejection (``InvalidInput``), then an installed-base rejection
    (``InstalledBaseValidationFailed`` — a lifecycle item without an
    installedBaseReference), same ``externalId``, different keys."""
    first = accept.create_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder",
            headers={"Idempotency-Key": "key-reason-1"},
            body=_create_body(external_id="po-5005", spec_id="unpublished-version"),
        ),
        None,
    )
    assert first["statusCode"] == 400
    lifecycle_body = _create_body(external_id="po-5005")
    lifecycle_body["productOrderItem"][0]["action"] = "modify"
    second = accept.create_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder",
            headers={"Idempotency-Key": "key-reason-2"},
            body=lifecycle_body,
        ),
        None,
    )
    assert second["statusCode"] == 400
    rows = [r for r in _audit_rows(dsql) if r["action"] == "reject"]
    assert len(rows) == 2  # different reasonCode → a second row IS recorded
    assert {r["context"]["reasonCode"] for r in rows} == {
        "InvalidInput",
        "InstalledBaseValidationFailed",
    }
    assert all(r["entity_id"] == "po-5005" for r in rows)


# ==========================================================================
# 4.3 — lifecycle write hooks
# ==========================================================================


def _seed_order(dsql: Any, *, external_id: str = "po-1001", **overrides: Any) -> str:
    """Seed a stored order (acknowledged) and return its id."""
    order_id = "a1b2c3d4-0000-4000-8000-000000000001"
    row: dict[str, Any] = {
        "id": order_id,
        "external_id": external_id,
        "state": "acknowledged",
        "category": "enterprise",
        "description": "old description",
        "priority": "normal",
        "requested_start_date": None,
        "requested_completion_date": "2027-03-01T00:00:00+00:00",
        "order_payload": {
            "relatedParty": [{"name": "Alice", "contactEmail": "a@b.com"}]
        },
        "agreement_reference_id": None,
        "agreement_reference_href": None,
        "intake_path": "transactional",
        "contracted_value_validation": None,
        "created_at": "2027-01-01T00:00:00+00:00",
        "updated_at": "2027-01-01T00:00:00+00:00",
    }
    row.update(overrides)
    dsql.seed("product_order", [row])
    return order_id


def test_order_update_is_auditable_with_old_new(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """The order-level PATCH writes one ``update`` entry with the changed-field
    old/new map."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql)
    result = orders.item_handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/productOrder/{order_id}",
            body={"description": "new description", "priority": "high"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    rows = [r for r in _audit_rows(dsql) if r["action"] == "update"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "productOrder"
    assert row["entity_id"] == "po-1001"
    assert row["old_values"]["description"] == "old description"
    assert row["new_values"]["description"] == "new description"
    assert row["old_values"]["priority"] == "normal"
    assert row["new_values"]["priority"] == "high"
    assert row["actor_id"] == ORDER_OPERATIONS.subject
    assert row["order_id"] == order_id


def test_empty_merge_patch_writes_no_update_entry(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """RC-AUD-2: an empty merge-patch (``{}`` — no patchable field present)
    commits the no-op content update but writes NO ``update`` entry — an
    entry with empty old/new maps would be a fabricated no-change entry, the
    same rule the m-2088 empty-diff ruling applies everywhere else."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql)
    result = orders.item_handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/productOrder/{order_id}",
            body={},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert [r for r in _audit_rows(dsql) if r["action"] == "update"] == []


def test_pii_bearing_field_is_redacted_not_stored(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """Spec scenario "A PII-bearing field is redacted, not stored": a contact
    email in the changed value is ``[redacted]`` on both sides; the real value
    appears nowhere in the entry."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql)
    result = orders.item_handler(
        make_api_event(
            method="PATCH",
            path=f"{BASE}/productOrder/{order_id}",
            body={
                "relatedParty": [
                    {"name": "Bob", "contactEmail": "secret-person@example.com"}
                ]
            },
        ),
        None,
    )
    assert result["statusCode"] == 200
    rows = [r for r in _audit_rows(dsql) if r["action"] == "update"]
    assert len(rows) == 1
    dumped = json.dumps(rows[0])
    assert "secret-person@example.com" not in dumped  # the real value nowhere
    assert "[redacted]" in dumped
    # The nested contactEmail key is redacted on the new side.
    new_related = rows[0]["new_values"]["relatedParty"]
    assert new_related[0]["contactEmail"] == "[redacted]"


def test_cancellation_is_fully_traceable(
    dsql: Any, vp: Any, as_caller: Any, moto_table: Any
) -> None:
    """Spec scenario "A cancellation is fully traceable": the cancellation
    transition records a ``stateChange`` entry (old/new state) naming the
    cancellation reason, with the actor + timestamp."""
    as_caller(ORDER_OPERATIONS)
    order_id = _seed_order(dsql, state="acknowledged")
    result = cancellation.cancel_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/cancelProductOrder",
            headers={"Idempotency-Key": "cancel-1"},
            body={
                "productOrder": {"id": order_id},
                "cancellationReason": "customer-requested",
            },
        ),
        None,
    )
    assert result["statusCode"] == 201
    rows = [r for r in _audit_rows(dsql) if r["action"] == "stateChange"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "productOrder"
    assert row["entity_id"] == "po-1001"
    assert row["old_values"] == {"state": "acknowledged"}
    assert row["new_values"] == {"state": "cancelled"}
    assert row["context"]["cancellationReason"] == "customer-requested"
    assert row["actor_id"] == ORDER_OPERATIONS.subject


# -- 4.3 (cont.) — the per-item revision update entry (m-2088 ruling) ------


def _seed_order_with_item(
    dsql: Any,
    *,
    order_id: str = "a1b2c3d4-0000-4000-8000-000000000001",
    external_id: str = "po-1001",
    item_key: str = "item-1",
    action: str = "add",
    quantity: int | None = 2,
    completion_date: str = "2027-03-01T00:00:00Z",
) -> str:
    """Seed a stored order (acknowledged) with one item whose ``item_payload``
    carries the ``requestedCompletionDate`` ``productCharacteristic`` — the
    m-2088 ruling's home for the item's requested completion date (no schema
    change)."""
    _seed_order(dsql, external_id=external_id)
    dsql.seed(
        "product_order_item",
        [
            {
                "id": f"item-uuid-{item_key}",
                "order_id": order_id,
                "item_key": item_key,
                "action": action,
                "quantity": quantity,
                "product_specification_id": ACTIVE_VERSION_ID,
                "product_specification_version": "1",
                "item_payload": {
                    "@type": "ProductOrderItem",
                    "id": item_key,
                    "action": action,
                    "product": {
                        "@type": "Product",
                        "productSpecification": {
                            "id": ACTIVE_VERSION_ID,
                            "version": "1",
                        },
                        "productCharacteristic": [
                            {
                                "name": "bandwidthMbps",
                                "valueType": "integer",
                                "value": 100,
                            },
                            {
                                "name": "requestedCompletionDate",
                                "valueType": "string",
                                "value": completion_date,
                            },
                        ],
                    },
                },
                "installed_base_entry_id": None,
                "installed_base_inventory_type": None,
                "installed_base_source_system": None,
                "installed_base_read_at": None,
                "created_at": "2027-01-01T00:00:00+00:00",
            }
        ],
    )
    return order_id


def _revision_item(
    *,
    item_id: str = "item-1",
    action: str = "add",
    quantity: int | None = 2,
    completion_date: str = "2027-03-15T00:00:00Z",
) -> dict[str, Any]:
    """A revision item staging the date as the ``requestedCompletionDate``
    ``productCharacteristic`` (the design's pinned seed-data correspondence)."""
    return {
        "id": item_id,
        "action": action,
        "quantity": quantity,
        "product": {
            "@type": "Product",
            "productSpecification": {
                "id": ACTIVE_VERSION_ID,
                "version": "1",
                "@type": "ProductSpecificationRef",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": 100},
                {
                    "name": "requestedCompletionDate",
                    "valueType": "string",
                    "value": completion_date,
                },
            ],
        },
    }


def _revision_body(
    *, original_order_id: str, external_id: str, items: list[dict[str, Any]]
) -> dict[str, Any]:
    body = _create_body(external_id=external_id)
    body["productOrderItem"] = items
    body["orderRelationship"] = [
        {"id": original_order_id, "relationshipType": "supplements"}
    ]
    return body


def test_item_date_change_is_auditable(
    dsql: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "An item date change is auditable" (design › Test design
    hooks correspondence 1): item fields change only through revisions — the
    revision stages the date as the ``requestedCompletionDate``
    ``productCharacteristic`` (m-2088 ruling) and the item-level ``update``
    entry carries the old/new dates as top-level keys, with ``order_id`` =
    the ORIGINAL order's uuid and ``context {revisionOrderId}``."""
    order_id = _seed_order_with_item(dsql)
    result = accept.create_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder",
            headers={"Idempotency-Key": "rev-date-1"},
            body=_revision_body(
                original_order_id=order_id,
                external_id="po-1001-rev1",
                items=[_revision_item()],
            ),
        ),
        None,
    )
    assert result["statusCode"] == 201
    revision_order_id = _body(result)["id"]
    rows = [r for r in _audit_rows(dsql) if r["action"] == "update"]
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "productOrderItem"
    assert row["entity_id"] == "item-1"
    # The changed characteristic is a top-level old/new key (the contract's
    # auditRecord example pins the shape).
    assert row["old_values"] == {"requestedCompletionDate": "2027-03-01T00:00:00Z"}
    assert row["new_values"] == {"requestedCompletionDate": "2027-03-15T00:00:00Z"}
    assert row["order_id"] == order_id  # the ORIGINAL order's uuid
    assert row["actor_id"] == ORDER_OPERATIONS.subject  # the revision's submitter
    assert row["actor_type"] == "human"
    assert set(row["context"]) == {"revisionOrderId"}
    assert row["context"]["revisionOrderId"] == revision_order_id
    # The ``revise`` entry on the original order accompanies it.
    revise_rows = [r for r in _audit_rows(dsql) if r["action"] == "revise"]
    assert len(revise_rows) == 1
    assert revise_rows[0]["entity_id"] == "po-1001"


def test_revision_records_what_changed(
    dsql: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """Spec scenario "A revision records what changed": the ``revise`` entry
    on the original order + the per-item changes — the modified item gets an
    ``update`` entry (old/new), the added item is covered by the generic
    per-item ``create`` (no extra revision-branch entry), and an unchanged
    item gets no ``update`` entry."""
    order_id = _seed_order_with_item(dsql)
    result = accept.create_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder",
            headers={"Idempotency-Key": "rev-changed-1"},
            body=_revision_body(
                original_order_id=order_id,
                external_id="po-1001-rev2",
                items=[
                    # modified: quantity 2 → 3 (the date stays — only the
                    # quantity key changes)
                    _revision_item(quantity=3, completion_date="2027-03-01T00:00:00Z"),
                    _revision_item(item_id="item-2", quantity=1),  # added
                ],
            ),
        ),
        None,
    )
    assert result["statusCode"] == 201
    revision_order_id = _body(result)["id"]
    rows = _audit_rows(dsql)
    revise = [r for r in rows if r["action"] == "revise"]
    assert len(revise) == 1
    assert revise[0]["entity_id"] == "po-1001"
    assert revise[0]["context"]["changes"] == [
        {"itemKey": "item-1", "action": "add"},
        {"itemKey": "item-2", "action": "add"},
    ]
    updates = [r for r in rows if r["action"] == "update"]
    assert len(updates) == 1  # only the modified item
    assert updates[0]["entity_id"] == "item-1"
    assert updates[0]["old_values"] == {"quantity": 2}
    assert updates[0]["new_values"] == {"quantity": 3}
    assert updates[0]["order_id"] == order_id
    # The added item: the generic acceptance hook's per-item ``create``
    # records it (order_id = the revision order's uuid) — no extra entry.
    added = [
        r
        for r in rows
        if r["action"] == "create"
        and r["entity_type"] == "productOrderItem"
        and r["entity_id"] == "item-2"
    ]
    assert len(added) == 1
    assert added[0]["order_id"] == revision_order_id


def test_unchanged_revision_item_produces_no_update_entry(
    dsql: Any, catalog: Any, publisher: Any, moto_table: Any
) -> None:
    """The empty-diff rule (m-2088): a revision that resubmits an item
    unchanged yields NO ``update`` entry — no fabricated changes (the D6
    ``revisionUntouched`` philosophy). The ``revise`` entry and the generic
    per-item ``create`` still exist."""
    order_id = _seed_order_with_item(dsql)
    result = accept.create_handler(
        make_api_event(
            method="POST",
            path=f"{BASE}/productOrder",
            headers={"Idempotency-Key": "rev-empty-1"},
            body=_revision_body(
                original_order_id=order_id,
                external_id="po-1001-rev3",
                items=[_revision_item(completion_date="2027-03-01T00:00:00Z")],
            ),
        ),
        None,
    )
    assert result["statusCode"] == 201
    assert [r for r in _audit_rows(dsql) if r["action"] == "update"] == []
    assert len([r for r in _audit_rows(dsql) if r["action"] == "revise"]) == 1


def test_revision_item_diffs_pure_rules() -> None:
    """The diff algorithm's pinned rules (m-2088), unit-level: a
    characteristic whose name equals a typed field name shadows that typed
    key; an empty diff yields no diff; an added item (no matching original
    ``item_key``) yields no diff."""
    original_items = [
        {
            "item_key": "item-1",
            "action": "add",
            "quantity": 2,
            "product_specification_id": "spec-1",
            "item_payload": {
                "product": {
                    "productCharacteristic": [
                        {"name": "requestedCompletionDate", "value": "2027-03-01"}
                    ]
                }
            },
        }
    ]
    # Identical resubmission → no diff (empty-diff rule).
    identical = accept.ItemCreate.model_validate(
        {
            "id": "item-1",
            "action": "add",
            "quantity": 2,
            "product": {
                "@type": "Product",
                "productSpecification": {"id": "spec-1", "version": "1"},
                "productCharacteristic": [
                    {"name": "requestedCompletionDate", "value": "2027-03-01"}
                ],
            },
        }
    )
    assert accept.revision_item_diffs(original_items, [identical]) == []
    # A characteristic named like a typed field shadows the typed key:
    # ``quantity`` characteristic 5 vs the row's typed quantity 2 (the date
    # characteristic is carried unchanged so the diff is quantity-only).
    shadowing = accept.ItemCreate.model_validate(
        {
            "id": "item-1",
            "action": "add",
            "quantity": None,
            "product": {
                "@type": "Product",
                "productSpecification": {"id": "spec-1", "version": "1"},
                "productCharacteristic": [
                    {"name": "quantity", "value": 5},
                    {"name": "requestedCompletionDate", "value": "2027-03-01"},
                ],
            },
        }
    )
    diffs = accept.revision_item_diffs(original_items, [shadowing])
    assert len(diffs) == 1
    assert diffs[0].item_key == "item-1"
    assert diffs[0].old_values == {"quantity": 2}
    assert diffs[0].new_values == {"quantity": 5}
    # An added item (unknown key) → no diff here.
    assert (
        accept.revision_item_diffs(
            original_items, [shadowing.model_copy(update={"id": "item-9"})]
        )
        == []
    )


# ==========================================================================
# 4.4 — the read surface
# ==========================================================================


def _seed_audit_row(
    dsql: Any,
    *,
    entity_id: str = "po-1001-item-2",
    entity_type: str = "productOrderItem",
    action: str = "update",
    actor_id: str = "pm-1",
    actor_type: str = "human",
    order_id: str | None = "a1b2c3d4-0000-4000-8000-000000000001",
    recorded_at: str = "2027-01-11T14:02:00+00:00",
) -> None:
    dsql.seed(
        AUDIT_TABLE,
        [
            {
                "id": f"audit-{entity_id}-{action}-{recorded_at}",
                "entity_type": entity_type,
                "entity_id": entity_id,
                "order_id": order_id,
                "action": action,
                "actor_id": actor_id,
                "actor_type": actor_type,
                "correlation_id": "corr-1",
                "old_values": {"requestedCompletionDate": "2027-03-01"},
                "new_values": {"requestedCompletionDate": "2027-03-15"},
                "context": {},
                "recorded_at": recorded_at,
            }
        ],
    )


def test_auditor_retrieves_an_item_history(dsql: Any, vp: Any, as_caller: Any) -> None:
    """Spec scenario "An auditor retrieves an item's history": the action
    filter, newest first, paging headers."""
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql)
    _seed_audit_row(dsql, action="update", recorded_at="2027-01-11T14:02:00+00:00")
    _seed_audit_row(dsql, action="update", recorded_at="2027-01-12T14:02:00+00:00")
    _seed_audit_row(dsql, action="create", recorded_at="2027-01-13T14:02:00+00:00")
    result = orders.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": "po-1001-item-2", "action": "update"}),
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 2
    assert all(entry["action"] == "update" for entry in body)
    assert body[0]["recordedAt"] == "2027-01-12T14:02:00+00:00"  # newest first
    assert result["headers"]["x-total-count"] == "2"
    assert result["headers"]["x-result-count"] == "2"


def test_history_filtered_by_time_window(dsql: Any, vp: Any, as_caller: Any) -> None:
    """Spec scenario "History is filtered by time window": only in-window
    entries are returned."""
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql)
    _seed_audit_row(dsql, recorded_at="2026-12-15T00:00:00+00:00")  # out (before)
    _seed_audit_row(dsql, recorded_at="2027-01-15T00:00:00+00:00")  # in
    _seed_audit_row(dsql, recorded_at="2027-02-15T00:00:00+00:00")  # out (after)
    result = orders.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode(
                {
                    "entityId": "po-1001-item-2",
                    "createdFrom": "2027-01-01T00:00:00Z",
                    "createdTo": "2027-01-31T23:59:59Z",
                }
            ),
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["recordedAt"] == "2027-01-15T00:00:00+00:00"


def test_unauthorized_caller_is_refused(dsql: Any, vp: Any, as_caller: Any) -> None:
    """Spec scenario "An unauthorized caller is refused": 403, zero entries
    disclosed (threat-model I-2 / V-2)."""
    as_caller(ORDER_OPERATIONS)
    vp.decision = "DENY"
    _seed_order(dsql)
    _seed_audit_row(dsql)
    result = orders.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": "po-1001-item-2"}),
        ),
        None,
    )
    assert result["statusCode"] == 403
    body = _body(result)
    assert body["code"] == "403"
    assert "oldValues" not in json.dumps(body)
    assert "po-1001-item-2" not in json.dumps(body.get("message", ""))


def test_history_of_an_unknown_entity_is_not_found(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """Spec scenario "History of an unknown entity is not found": 404 for an
    entityId that is neither an order, an item, nor an audited entity."""
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql)
    result = orders.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": "po-9999-item-9"}),
        ),
        None,
    )
    assert result["statusCode"] == 404
    body = _body(result)
    assert body["code"] == "404"
    assert body["reason"] == "NotFound"


def test_reject_only_order_found_by_external_id(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """The reject-only case: an intake-rejected order is audited but never
    stored — its trail is reachable by ``externalId`` (the audit-known
    existence check)."""
    as_caller(ORDER_OPERATIONS)
    # No product_order row — only the audit_record (reject entry).
    _seed_audit_row(
        dsql,
        entity_id="po-3003",
        entity_type="productOrder",
        action="reject",
        order_id=None,
    )
    result = orders.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": "po-3003"}),
        ),
        None,
    )
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body) == 1
    assert body[0]["action"] == "reject"


def test_entries_cannot_be_modified_or_deleted(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """Spec scenario "Entries cannot be modified or deleted": every write
    method on /auditRecord is refused with a TMF-shaped 405 and the entry set
    is unchanged (threat-model T-1 / V-1)."""
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql)
    _seed_audit_row(dsql)
    before = len(_audit_rows(dsql))
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = router.handler(
            make_api_event(
                method=method,
                path=f"{BASE}/auditRecord",
                body={"entityId": "po-1001-item-2"},
            ),
            None,
        )
        assert response["statusCode"] == 405, method
        body = json.loads(response["body"])
        assert body["code"] == "405"
        assert body["reason"] == "MethodNotAllowed"
        assert body["status"] == "405"
    assert len(_audit_rows(dsql)) == before


def test_fields_allow_list_and_vocabulary_filters(
    dsql: Any, vp: Any, as_caller: Any
) -> None:
    """An unknown ``fields=`` attribute and an out-of-vocabulary filter are
    TMF 400s."""
    as_caller(ORDER_OPERATIONS)
    _seed_order(dsql)
    bad_fields = orders.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": "po-1001", "fields": "entityId,bogus"}),
        ),
        None,
    )
    assert bad_fields["statusCode"] == 400
    bad_action = orders.list_audit_record_handler(
        make_api_event(
            method="GET",
            path=f"{BASE}/auditRecord",
            query_string=urlencode({"entityId": "po-1001", "action": "notAnAction"}),
        ),
        None,
    )
    assert bad_action["statusCode"] == 400


# ==========================================================================
# 8.3 — re-audit residual: the reject fold SQL is a fixed literal
# (design §E.0.5, m-3234; task 8.3)
# ==========================================================================

#: The reject fold subquery — captured from the pre-edit fakedb ``executed``
#: statement before the f-string was replaced (byte-identity proof +
#: regression pin, design §E.3). Four ``%s`` placeholders, all values bound.
_FOLD_SQL_TEXT = (
    "SELECT 1 FROM audit_record WHERE entity_type = %s AND entity_id = %s "
    "AND action = %s AND context->>'reasonCode' = %s"
)
_REJECT_INSERT_SQL_TEXT = (
    "INSERT INTO audit_record (entity_type, entity_id, order_id, action, "
    "actor_id, actor_type, correlation_id, old_values, new_values, context) "
    "SELECT %s, %s, %s, %s, %s, %s, %s, %s, %s, %s "
    "WHERE NOT EXISTS (SELECT 1 FROM audit_record WHERE entity_type = %s "
    "AND entity_id = %s AND action = %s AND context->>'reasonCode' = %s)"
)


def test_write_reject_fold_sql_golden_is_byte_identical(dsql: Any) -> None:
    """Task 8.3 golden: the reject conditional INSERT is byte-identical to the
    pre-edit captured statement and the fold subquery carries exactly its four
    bound ``%s`` placeholders (no value interpolated into the SQL text)."""
    audit.write_reject(
        dsql,
        entity_id="po-3003",
        actor=("user-1", "human"),
        correlation_id="corr-1",
        reason_code="InvalidInput",
    )
    assert len(dsql.executed) == 1
    sql, params = dsql.executed[0]
    assert sql == _REJECT_INSERT_SQL_TEXT
    assert _FOLD_SQL_TEXT in sql
    assert _FOLD_SQL_TEXT.count("%s") == 4
    assert params is not None
    # 10 row values + the four fold params (productOrder, entity_id, reject,
    # reason_code) in order.
    assert len(params) == 14
    assert params[10:] == ("productOrder", "po-3003", "reject", "InvalidInput")
    assert "po-3003" not in sql
    assert "InvalidInput" not in sql


def _write_reject_fold_sql_node() -> ast.expr:
    """The AST node of ``write_reject``'s ``fold_sql`` keyword argument."""
    tree = ast.parse(Path(audit.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "write_reject":
            for call in ast.walk(node):
                if isinstance(call, ast.Call):
                    for keyword in call.keywords:
                        if keyword.arg == "fold_sql":
                            return keyword.value
    raise AssertionError("write_reject has no fold_sql keyword argument")


def test_write_reject_fold_sql_is_a_fixed_literal_not_an_fstring() -> None:
    """Task 8.3 / design §E.0.5: ``write_reject`` passes the fold subquery as
    one fixed string literal (no f-string interpolation of ``AUDIT_TABLE``),
    so the §F.1 repository guard reports zero flagged nodes in ``audit.py``."""
    node = _write_reject_fold_sql_node()
    assert isinstance(node, ast.Constant)
    assert node.value == _FOLD_SQL_TEXT
