"""Unit tests for the productSpecification handlers (tasks 4.2, 4.3, 5.1).

Driven through the router (the Lambda entry point) with the in-memory DSQL,
the fake policy client and the fake hub publisher — no AWS. Covers the TMF630
conventions (paging headers, ``fields=``, filters), the fail-closed Cedar
authorization, the idempotency behavior, the merge-patch allowlist and
validation order, the delete guards and the transactional-outbox event
publication.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from product_catalog_principals import CATALOG_MANAGER, PM

from product_catalog import repository, router

BASE = "/tmf-api/productCatalogManagement/v5"
COLLECTION = f"{BASE}/productSpecification"


def _item(id_: str) -> str:
    return f"{COLLECTION}/{id_}"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed_spec(
    dsql: Any,
    *,
    name: str = "Spec A",
    lifecycle_status: str = "draft",
    family_key: str = "family-a",
    version_number: int = 1,
) -> str:
    spec_id = str(uuid.uuid4())
    dsql.seed(
        "product_specification",
        [
            {
                "id": spec_id,
                "family_key": family_key,
                "family_name": "Family A",
                "version_number": version_number,
                "name": name,
                "description": "desc",
                "lifecycle_status": lifecycle_status,
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
            }
        ],
    )
    return spec_id


# ==========================================================================
# Read handlers (4.2) — auth-only, no Cedar call
# ==========================================================================


def test_list_returns_paging_headers(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    for i in range(3):
        _seed_spec(dsql, name=f"Spec {i}", family_key=f"family-{i}")
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="offset=0&limit=10"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "3"
    assert len(_body(result)) == 3


def test_list_pagination_is_consistent_with_query(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    for i in range(12):
        _seed_spec(dsql, name=f"Spec {i}", family_key=f"family-{i}")
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="offset=0&limit=10"
    )
    result = router.handler(event, None)
    assert result["headers"]["x-total-count"] == "12"
    assert result["headers"]["x-result-count"] == "10"
    assert len(_body(result)) == 10


def test_list_filters_by_lifecycle_status(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    _seed_spec(dsql, name="Draft", lifecycle_status="draft", family_key="f1")
    _seed_spec(dsql, name="Testing", lifecycle_status="test", family_key="f2")
    _seed_spec(dsql, name="Active", lifecycle_status="active", family_key="f3")
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="lifecycleStatus=test"
    )
    result = router.handler(event, None)
    items = _body(result)
    assert all(item["lifecycleStatus"] == "test" for item in items)
    assert len(items) == 1
    assert items[0]["name"] == "Testing"


def test_list_rejects_invalid_lifecycle_status_filter(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="lifecycleStatus=bogus"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400


def test_list_fields_projection(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    _seed_spec(dsql)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="fields=name,lifecycleStatus"
    )
    result = router.handler(event, None)
    item = _body(result)[0]
    # identity + required + selected are kept; description is dropped.
    assert item["name"] == "Spec A"
    assert item["lifecycleStatus"] == "draft"
    assert "description" not in item


def test_list_rejects_unknown_fields_attribute(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(method="GET", path=COLLECTION, query_string="fields=bogus")
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "bogus" in _body(result)["message"]


def test_get_returns_spec_with_children(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql)
    event = make_api_event(method="GET", path=_item(spec_id))
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == spec_id
    assert body["@type"] == "ProductSpecification"
    assert body["href"] == _item(spec_id)
    assert "characteristics" in body
    assert "serviceLinks" in body


def test_get_unknown_id_returns_404(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(method="GET", path=_item(str(uuid.uuid4())))
    result = router.handler(event, None)
    assert result["statusCode"] == 404
    error = _body(result)
    assert error["code"] and error["reason"]


def test_reads_make_no_cedar_call(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    _seed_spec(dsql)
    router.handler(make_api_event(method="GET", path=COLLECTION), None)
    router.handler(make_api_event(method="GET", path=_item("x")), None)
    assert vp.calls == []  # reads are auth-only (D8)


# ==========================================================================
# Create handler (4.3) — Cedar + idempotency
# ==========================================================================


def test_create_with_catalog_manager_succeeds(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={"name": "OTT Security + DIA Bundle", "description": "Enterprise bundle"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["name"] == "OTT Security + DIA Bundle"
    assert body["lifecycleStatus"] == "draft"
    assert body["version"] == 1
    assert result["headers"]["location"] == body["href"]
    # Creation publishes no event.
    assert publisher.published == []


def test_create_cedar_deny_returns_403_nothing_changed(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(PM)  # no catalogManager role
    vp.decision = "EXPLICIT_DENY"
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={"name": "Spec"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 403
    assert dsql.tables.get("product_specification", []) == []


def test_create_vp_outage_returns_503_fail_closed(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    vp.raises = RuntimeError("VP unavailable")
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={"name": "Spec"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "PolicyServiceUnavailable"
    assert dsql.tables.get("product_specification", []) == []


def test_create_without_idempotency_key_returns_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(method="POST", path=COLLECTION, body={"name": "Spec"})
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


def test_create_duplicate_key_returns_original_result(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {"name": "OTT Security + DIA Bundle"}
    first = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "key-1"},
            body=body,
        ),
        None,
    )
    second = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "key-1"},
            body=body,
        ),
        None,
    )
    assert first["statusCode"] == 201
    assert second["statusCode"] == 201
    assert _body(first)["id"] == _body(second)["id"]
    # Exactly one specification was created.
    assert len(dsql.tables["product_specification"]) == 1


def test_create_different_keys_create_separate_specifications(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {"name": "OTT Security + DIA Bundle"}
    first = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "key-1"},
            body=body,
        ),
        None,
    )
    second = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "key-2"},
            body=body,
        ),
        None,
    )
    assert _body(first)["id"] != _body(second)["id"]
    assert len(dsql.tables["product_specification"]) == 2


def test_create_rejects_unknown_key_naming_it(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={"name": "Spec", "lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "lifecycleStatus" in _body(result)["message"]
    assert dsql.tables.get("product_specification", []) == []


def test_create_rejects_invalid_characteristic_naming_it(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "Spec",
            "characteristics": [{"name": "bandwidthMbps", "valueType": "image"}],
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "bandwidthMbps" in _body(result)["message"]
    assert dsql.tables.get("product_specification", []) == []


def test_create_explicit_version_conflict_returns_409(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    _seed_spec(dsql, family_key="family-a", version_number=2)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={"name": "Spec", "familyName": "Family A", "version": 2},
    )
    # Force the unique violation on the spec INSERT.
    dsql._unique_violation_on = "INSERT INTO product_specification"
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "AlreadyProcessed"


# ==========================================================================
# Item handler — PATCH (4.3 / 3.3 / 5.1)
# ==========================================================================


def test_patch_transition_publishes_one_event_in_same_transaction(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="test")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={
            "X-Correlation-Id": "corr-1",
            "Content-Type": "application/merge-patch+json",
        },
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    assert _body(result)["lifecycleStatus"] == "active"

    # Exactly one outbox row, written in the same transaction as the state change.
    outbox_rows = dsql.tables.get("product_catalog_outbox", [])
    assert len(outbox_rows) == 1
    envelope = outbox_rows[0]["payload"]
    assert (
        envelope["type"]
        == "galaxy.product-catalog.ProductSpecificationStateChangeEvent"
    )
    assert envelope["source"] == "urn:galaxy:product-catalog"
    assert envelope["subject"] == spec_id
    assert envelope["correlationid"] == "corr-1"
    assert "orderid" not in envelope
    assert (
        envelope["data"]["event"]["productSpecification"]["lifecycleStatus"] == "active"
    )
    assert envelope["data"]["eventId"] == envelope["id"]

    # Published after commit, and the row marked published.
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == spec_id
    assert outbox_rows[0].get("published_at") is not None


def test_patch_rejected_transition_publishes_nothing(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "retired"},  # draft -> retired not allowed
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    assert "draft -> retired" in _body(result)["message"]
    # State unchanged, no outbox row, no event.
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["lifecycle_status"] == "draft"
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []


def test_patch_backwards_transition_is_409(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="active")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "test"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409


def test_patch_retired_is_terminal(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="retired")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409


def test_patch_content_edit_on_draft_succeeds_no_event(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"description": "Revised description"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    assert _body(result)["description"] == "Revised description"
    # Name unchanged (merge-patch: only the patched field changes).
    assert _body(result)["name"] == "Spec A"
    # A content edit is not a transition — no event.
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []


def test_patch_content_edit_on_active_is_409(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="active")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"characteristics": [{"name": "c", "valueType": "string"}]},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    assert "immutable" in _body(result)["message"].lower()


def test_patch_unknown_key_is_400_on_draft_and_active_never_409(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    draft_id = _seed_spec(dsql, lifecycle_status="draft", family_key="f-draft")
    active_id = _seed_spec(dsql, lifecycle_status="active", family_key="f-active")
    for spec_id, key in (
        (draft_id, "familyName"),
        (active_id, "familyName"),
        (draft_id, "version"),
        (active_id, "version"),
    ):
        event = make_api_event(
            method="PATCH",
            path=_item(spec_id),
            headers={"Content-Type": "application/merge-patch+json"},
            body={key: "x"},
        )
        result = router.handler(event, None)
        assert result["statusCode"] == 400, f"{key} on {spec_id} should be 400"
        assert key in _body(result)["message"]


def test_patch_null_value_is_400(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"description": None},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400


def test_patch_unknown_id_is_404_before_key_check(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="PATCH",
        path=_item(str(uuid.uuid4())),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"familyName": "x"},  # unknown key, but the id is unknown first
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 404


def test_patch_valid_transition_with_invalid_content_is_400_applies_nothing(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="test")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={
            "lifecycleStatus": "active",
            "characteristics": [{"name": "c", "valueType": "image"}],  # invalid
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    # Nothing applied: state unchanged, no outbox row, no event.
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["lifecycle_status"] == "test"
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []


def test_patch_active_to_retired_is_allowed(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="active")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "retired"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    assert _body(result)["lifecycleStatus"] == "retired"


def test_patch_requires_cedar(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(PM)
    vp.decision = "EXPLICIT_DENY"
    spec_id = _seed_spec(dsql, lifecycle_status="test")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 403


# ==========================================================================
# Item handler — DELETE (4.3 / 3.4)
# ==========================================================================


def test_delete_unreferenced_draft_succeeds_then_404(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    result = router.handler(make_api_event(method="DELETE", path=_item(spec_id)), None)
    assert result["statusCode"] == 204
    # Subsequent read is 404.
    after = router.handler(make_api_event(method="GET", path=_item(spec_id)), None)
    assert after["statusCode"] == 404


def test_delete_active_is_409(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="active")
    result = router.handler(make_api_event(method="DELETE", path=_item(spec_id)), None)
    assert result["statusCode"] == 409
    # Still readable.
    after = router.handler(make_api_event(method="GET", path=_item(spec_id)), None)
    assert after["statusCode"] == 200


def test_delete_referenced_is_409_and_still_readable(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    dsql.seed(
        "product_spec_usage",
        [
            {
                "id": str(uuid.uuid4()),
                "specification_id": spec_id,
                "consumer_component": "product-ordering",
                "external_ref": "order-1",
            }
        ],
    )
    result = router.handler(make_api_event(method="DELETE", path=_item(spec_id)), None)
    assert result["statusCode"] == 409
    after = router.handler(make_api_event(method="GET", path=_item(spec_id)), None)
    assert after["statusCode"] == 200


def test_delete_requires_cedar(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(PM)
    vp.decision = "EXPLICIT_DENY"
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    result = router.handler(make_api_event(method="DELETE", path=_item(spec_id)), None)
    assert result["statusCode"] == 403
    # Still present.
    assert len(dsql.tables["product_specification"]) == 1


# ==========================================================================
# Service-link handler (4.3)
# ==========================================================================


def test_service_link_adds_link_and_returns_updated_spec(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        headers={"Idempotency-Key": "link-1"},
        body={"serviceSpecification": {"id": "ss-1"}, "role": "CFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert len(body["serviceLinks"]) == 1
    assert body["serviceLinks"][0]["role"] == "CFS"
    assert body["serviceLinks"][0]["serviceSpecification"]["id"] == "ss-1"


def test_service_link_empty_reference_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        headers={"Idempotency-Key": "link-1"},
        body={"serviceSpecification": {"id": "  "}, "role": "CFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert dsql.tables.get("product_service_link", []) == []


def test_service_link_unknown_role_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        headers={"Idempotency-Key": "link-1"},
        body={"serviceSpecification": {"id": "ss-1"}, "role": "XFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert dsql.tables.get("product_service_link", []) == []


def test_service_link_on_active_is_409(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="active")
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        headers={"Idempotency-Key": "link-1"},
        body={"serviceSpecification": {"id": "ss-1"}, "role": "CFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409


def test_service_link_requires_idempotency_key(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        body={"serviceSpecification": {"id": "ss-1"}, "role": "CFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


# ==========================================================================
# Event publication failure (5.1) — the 200 is unaffected, sweeper recovers
# ==========================================================================


def test_patch_publish_failure_leaves_row_unpublished_and_200_unaffected(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    from galaxy_common.events import HubPublishError

    as_caller(CATALOG_MANAGER)
    publisher.raises = HubPublishError(503, "hub unavailable")
    spec_id = _seed_spec(dsql, lifecycle_status="test")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    # The transition committed — the 200 is unaffected by the publish failure.
    assert result["statusCode"] == 200
    # The outbox row exists but stays unpublished (the sweeper recovers it).
    outbox_rows = dsql.tables.get("product_catalog_outbox", [])
    assert len(outbox_rows) == 1
    assert outbox_rows[0].get("published_at") is None


def test_create_without_name_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # Spec scenario: "Invalid creation payload is rejected" — no name → 400.
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={"description": "no name here"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "name" in _body(result)["message"]
    assert dsql.tables.get("product_specification", []) == []


def test_create_without_body_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST", path=COLLECTION, headers={"Idempotency-Key": "key-1"}
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400


# ==========================================================================
# Contract-conformance fixes (test-2, test-3)
# ==========================================================================


def test_list_rejects_empty_name_filter(as_caller: Any, dsql: Any) -> None:
    # test-2: the contract's NameFilter declares minLength 1; an empty value
    # (?name=) is a schema violation → 400, not "no filter" with a 200.
    as_caller(CATALOG_MANAGER)
    _seed_spec(dsql)
    event = make_api_event(method="GET", path=COLLECTION, query_string="name=")
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"


def test_list_non_empty_name_filter_still_works(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    _seed_spec(dsql, name="Target")
    _seed_spec(dsql, name="Other", family_key="f-other")
    event = make_api_event(method="GET", path=COLLECTION, query_string="name=Target")
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    items = _body(result)
    assert len(items) == 1
    assert items[0]["name"] == "Target"


def test_create_rejects_non_string_service_link_ref(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # test-3 via create: a non-string @type in a service-link reference is a
    # 400, not silently dropped.
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "Spec",
            "serviceLinks": [
                {"serviceSpecification": {"@type": [], "href": "0"}, "role": "CFS"}
            ],
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert dsql.tables.get("product_specification", []) == []


def test_service_link_rejects_non_string_ref(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # test-3 via serviceLink.
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        headers={"Idempotency-Key": "link-1"},
        body={"serviceSpecification": {"id": [], "href": "0"}, "role": "CFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert dsql.tables.get("product_service_link", []) == []


# ==========================================================================
# Review-fix regressions (rc-1/sr-2, rc-2, rc-4, sr-1)
# ==========================================================================


def test_patch_invalid_fields_rejected_before_applying(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # rc-1/sr-2 regression: fields= is validated BEFORE the mutation, so an
    # invalid selection is a 400 and the change is NOT applied (no state
    # change, no outbox row, no event).
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="test")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        query_string="fields=bogus",
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["lifecycle_status"] == "test"  # unchanged
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []


def test_service_link_invalid_fields_rejected_before_applying(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    # rc-1/sr-2 regression on the serviceLink path.
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        query_string="fields=bogus",
        headers={"Idempotency-Key": "link-1"},
        body={"serviceSpecification": {"id": "ss-1"}, "role": "CFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert dsql.tables.get("product_service_link", []) == []


def test_list_rejects_empty_offset(as_caller: Any, dsql: Any) -> None:
    # rc-4: an empty ?offset= is a schema violation (integer with minimum),
    # not a silent coercion to the default.
    as_caller(CATALOG_MANAGER)
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="offset="), None
    )
    assert result["statusCode"] == 400


def test_list_rejects_empty_limit(as_caller: Any, dsql: Any) -> None:
    as_caller(CATALOG_MANAGER)
    result = router.handler(
        make_api_event(method="GET", path=COLLECTION, query_string="limit="), None
    )
    assert result["statusCode"] == 400


def test_list_absent_paging_still_uses_defaults(as_caller: Any, dsql: Any) -> None:
    # rc-4 must not break the absent-parameter case (defaults 0/50).
    as_caller(CATALOG_MANAGER)
    _seed_spec(dsql)
    result = router.handler(make_api_event(method="GET", path=COLLECTION), None)
    assert result["statusCode"] == 200


def test_patch_reload_none_returns_404_not_500(
    as_caller: Any, dsql: Any, vp: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # rc-2: a concurrent delete between the commit and the post-mutation reload
    # makes the reload return None — the handler answers 404, not a KeyError
    # → contained 500.
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="test")
    real_load = repository.load_specification
    calls = {"n": 0}

    def fake_load(conn: Any, sid: str) -> Any:
        calls["n"] += 1
        if calls["n"] >= 2:  # the reload after the mutation
            return None
        return real_load(conn, sid)

    monkeypatch.setattr(repository, "load_specification", fake_load)
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 404


def test_service_link_reload_none_returns_404_not_500(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # rc-2 on the serviceLink path.
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="draft")
    real_load = repository.load_specification
    calls = {"n": 0}

    def fake_load(conn: Any, sid: str) -> Any:
        calls["n"] += 1
        if calls["n"] >= 2:
            return None
        return real_load(conn, sid)

    monkeypatch.setattr(repository, "load_specification", fake_load)
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        headers={"Idempotency-Key": "link-1"},
        body={"serviceSpecification": {"id": "ss-1"}, "role": "CFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 404


def test_patch_unauthorized_unknown_id_returns_403_not_404(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # sr-1: authorize runs BEFORE the load, so an unauthorized caller gets 403
    # even for an unknown id — the load (which would 404) never reveals
    # existence (enumeration-oracle path closed).
    as_caller(PM)
    vp.decision = "EXPLICIT_DENY"
    event = make_api_event(
        method="PATCH",
        path=_item(str(uuid.uuid4())),  # unknown id
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 403


def test_delete_unauthorized_unknown_id_returns_403_not_404(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # sr-1 on the delete path.
    as_caller(PM)
    vp.decision = "EXPLICIT_DENY"
    result = router.handler(
        make_api_event(method="DELETE", path=_item(str(uuid.uuid4()))), None
    )
    assert result["statusCode"] == 403
