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
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_catalog_principals import CATALOG_MANAGER, PM

from product_catalog import deps, repository, router
from product_catalog.service_catalog_client import ArchetypeView, ModifierView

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
    archetype: str | None = None,
    modifiers: list[dict[str, Any]] | None = None,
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
                "environment": "dev",
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
                "archetype_code": archetype,
                "modifiers": modifiers,
            }
        ],
    )
    return spec_id


# ==========================================================================
# Declaration fixtures (task 6.2 — Workflow D)
# ==========================================================================

MANAGED_HARDWARE = "managed-hardware-service"
PURE_SERVICE = "pure-service"
ALL_MODIFIER_CODES = (
    "siteBound",
    "equipmentOwnership",
    "delivery",
    "buildRequired",
    "billingModel",
    "install",
    "highAvailability",
    "quantitySeat",
)


def _sorted_modifiers(modifiers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(modifiers, key=lambda item: str(item["modifier"]))


def _managed_hardware_modifiers(
    *, install: str = "self", quantity_min: int = 1, quantity_max: int = 50
) -> list[dict[str, Any]]:
    return [
        {"modifier": "siteBound", "value": "yes"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "install", "value": install},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "quantitySeat", "minimum": quantity_min, "maximum": quantity_max},
    ]


def _pure_service_modifiers() -> list[dict[str, Any]]:
    return [
        {"modifier": "billingModel", "value": "usage"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
        {"modifier": "highAvailability", "value": "no"},
    ]


def _modifier_views() -> tuple[ModifierView, ...]:
    return (
        ModifierView(
            code="siteBound",
            status="active",
            value_type="enumerated",
            allowed_values=("yes", "no"),
        ),
        ModifierView(
            code="equipmentOwnership",
            status="active",
            value_type="enumerated",
            allowed_values=("rental", "byo", "purchase"),
        ),
        ModifierView(
            code="delivery",
            status="active",
            value_type="enumerated",
            allowed_values=("onNet", "offNet", "partner", "external"),
        ),
        ModifierView(
            code="buildRequired",
            status="active",
            value_type="enumerated",
            allowed_values=("yes", "no"),
        ),
        ModifierView(
            code="billingModel",
            status="active",
            value_type="enumerated",
            allowed_values=(
                "flatRecurring",
                "tiered",
                "perSeat",
                "usage",
                "oneTime",
                "milestone",
            ),
        ),
        ModifierView(
            code="install",
            status="active",
            value_type="enumerated",
            allowed_values=("self", "pro", "takeover", "none"),
        ),
        ModifierView(
            code="highAvailability",
            status="active",
            value_type="enumerated",
            allowed_values=("yes", "no"),
        ),
        ModifierView(
            code="quantitySeat",
            status="active",
            value_type="integer",
            minimum=1,
            maximum=10000,
        ),
    )


def _archetype_views() -> dict[str, ArchetypeView]:
    return {
        MANAGED_HARDWARE: ArchetypeView(
            code=MANAGED_HARDWARE,
            status="active",
            applicable_modifiers=ALL_MODIFIER_CODES,
            ponr_milestone="Service activated",
        ),
        PURE_SERVICE: ArchetypeView(
            code=PURE_SERVICE,
            status="active",
            applicable_modifiers=(
                "billingModel",
                "quantitySeat",
                "highAvailability",
            ),
            ponr_milestone="Service activated",
        ),
    }


def _unavailable_error() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="UpstreamUnavailable",
        message="the archetype and modifier registry is unavailable (timed out)",
    )


class FakeServiceCatalogClient:
    """Registry fake recording forwarded headers and bounding the call count."""

    def __init__(self, *, raises: TmfApiError | None = None) -> None:
        self.archetypes: dict[str, ArchetypeView] = _archetype_views()
        self.modifiers: tuple[ModifierView, ...] = _modifier_views()
        self.raises = raises
        self.archetype_calls: list[dict[str, Any]] = []
        self.modifier_calls: list[dict[str, Any]] = []

    def get_archetype(
        self,
        code: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ArchetypeView | None:
        self.archetype_calls.append(
            {
                "code": code,
                "authorization": authorization,
                "correlation_id": correlation_id,
                "traceparent": traceparent,
            }
        )
        if self.raises is not None:
            raise self.raises
        return self.archetypes.get(code)

    def list_active_modifiers(
        self,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ModifierView, ...]:
        self.modifier_calls.append(
            {
                "authorization": authorization,
                "correlation_id": correlation_id,
                "traceparent": traceparent,
            }
        )
        if self.raises is not None:
            raise self.raises
        return self.modifiers


@pytest.fixture
def registry() -> FakeServiceCatalogClient:
    client = FakeServiceCatalogClient()
    deps.set_service_catalog_client(client)
    return client


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get("product_catalog_audit_record", []))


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
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "OTT Security + DIA Bundle",
            "description": "Enterprise bundle",
            "archetype": MANAGED_HARDWARE,
            "modifiers": _managed_hardware_modifiers(),
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["name"] == "OTT Security + DIA Bundle"
    assert body["lifecycleStatus"] == "draft"
    assert body["version"] == 1
    assert body["archetype"] == MANAGED_HARDWARE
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
        body={
            "name": "Spec",
            "archetype": MANAGED_HARDWARE,
            "modifiers": _managed_hardware_modifiers(),
        },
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
        body={
            "name": "Spec",
            "archetype": MANAGED_HARDWARE,
            "modifiers": _managed_hardware_modifiers(),
        },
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
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "OTT Security + DIA Bundle",
        "archetype": MANAGED_HARDWARE,
        "modifiers": _managed_hardware_modifiers(),
    }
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
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "OTT Security + DIA Bundle",
        "archetype": MANAGED_HARDWARE,
        "modifiers": _managed_hardware_modifiers(),
    }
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
        body={
            "name": "Spec",
            "archetype": MANAGED_HARDWARE,
            "modifiers": _managed_hardware_modifiers(),
            "lifecycleStatus": "active",
        },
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
            "archetype": MANAGED_HARDWARE,
            "modifiers": _managed_hardware_modifiers(),
            "characteristics": [{"name": "bandwidthMbps", "valueType": "image"}],
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "bandwidthMbps" in _body(result)["message"]
    assert dsql.tables.get("product_specification", []) == []


def test_create_explicit_version_conflict_returns_409(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    _seed_spec(dsql, family_key="family-a", version_number=2)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "Spec",
            "familyName": "Family A",
            "version": 2,
            "archetype": MANAGED_HARDWARE,
            "modifiers": _managed_hardware_modifiers(),
        },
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
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="test",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers()),
    )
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
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="test",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers()),
    )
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
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    from galaxy_common.events import HubPublishError

    as_caller(CATALOG_MANAGER)
    publisher.raises = HubPublishError(503, "hub unavailable")
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="test",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers()),
    )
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
        body={
            "description": "no name here",
            "archetype": MANAGED_HARDWARE,
            "modifiers": _managed_hardware_modifiers(),
        },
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
            "archetype": MANAGED_HARDWARE,
            "modifiers": _managed_hardware_modifiers(),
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
    as_caller: Any,
    dsql: Any,
    vp: Any,
    registry: FakeServiceCatalogClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # rc-2: a concurrent delete between the commit and the post-mutation reload
    # makes the reload return None — the handler answers 404, not a KeyError
    # → contained 500.
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="test",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers()),
    )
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


# ==========================================================================
# Declaration flows (task 6.2 — Workflow D)
# ==========================================================================


def _message(result: dict[str, Any]) -> str:
    return str(_body(result).get("message") or "")


def test_product_catalog__declare_archetype_and_modifiers__valid_declaration_stored_and_readable(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Managed SD-WAN",
        "archetype": MANAGED_HARDWARE,
        "modifiers": _managed_hardware_modifiers(),
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    created = _body(result)
    assert created["archetype"] == MANAGED_HARDWARE
    assert created["modifiers"] == _sorted_modifiers(_managed_hardware_modifiers())
    assert result["headers"]["location"] == created["href"]

    read = router.handler(make_api_event(method="GET", path=_item(created["id"])), None)
    assert read["statusCode"] == 200
    fetched = _body(read)
    assert fetched["archetype"] == MANAGED_HARDWARE
    assert fetched["modifiers"] == _sorted_modifiers(_managed_hardware_modifiers())
    install = next(
        item for item in fetched["modifiers"] if item["modifier"] == "install"
    )
    assert install["value"] == "self"
    quantity = next(
        item for item in fetched["modifiers"] if item["modifier"] == "quantitySeat"
    )
    assert quantity["minimum"] == 1
    assert quantity["maximum"] == 50
    # Creation publishes no event; it writes one audit row with the declaration.
    assert publisher.published == []
    audit_rows = _audit_rows(dsql)
    assert len(audit_rows) == 1
    new_values = json.loads(audit_rows[0]["new_values"])
    assert new_values["archetype"] == MANAGED_HARDWARE
    assert new_values["modifiers"] == _sorted_modifiers(_managed_hardware_modifiers())


def test_product_catalog__declare_archetype_and_modifiers__forwards_token_correlation_and_traceparent(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Managed SD-WAN",
        "archetype": MANAGED_HARDWARE,
        "modifiers": _managed_hardware_modifiers(),
    }
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={
            "Idempotency-Key": "key-1",
            "Authorization": "Bearer caller-token",
            "X-Correlation-Id": "corr-1",
            "traceparent": traceparent,
        },
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    assert len(registry.archetype_calls) == 1
    assert registry.archetype_calls[0] == {
        "code": MANAGED_HARDWARE,
        "authorization": "Bearer caller-token",
        "correlation_id": "corr-1",
        "traceparent": traceparent,
    }
    # At most two bounded GETs per validation.
    assert len(registry.modifier_calls) == 1
    assert registry.modifier_calls[0] == {
        "authorization": "Bearer caller-token",
        "correlation_id": "corr-1",
        "traceparent": traceparent,
    }


def test_product_catalog__declare_archetype_and_modifiers__missing_archetype_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {"name": "Managed SD-WAN", "modifiers": _managed_hardware_modifiers()}
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "archetype" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []
    assert registry.archetype_calls == []


def test_product_catalog__declare_archetype_and_modifiers__missing_applicable_modifier_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    declarations = [
        item for item in _managed_hardware_modifiers() if item["modifier"] != "install"
    ]
    body = {
        "name": "Managed SD-WAN",
        "archetype": MANAGED_HARDWARE,
        "modifiers": declarations,
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "install" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []


def test_product_catalog__declare_archetype_and_modifiers__unknown_archetype_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Managed SD-WAN",
        "archetype": "smart-toaster",
        "modifiers": _managed_hardware_modifiers(),
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "smart-toaster" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []


def test_product_catalog__declare_archetype_and_modifiers__retired_archetype_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    registry.archetypes[MANAGED_HARDWARE] = ArchetypeView(
        code=MANAGED_HARDWARE,
        status="retired",
        applicable_modifiers=ALL_MODIFIER_CODES,
        ponr_milestone="Service activated",
    )
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Managed SD-WAN",
        "archetype": MANAGED_HARDWARE,
        "modifiers": _managed_hardware_modifiers(),
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert MANAGED_HARDWARE in _message(result)
    assert "retired" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []


def test_product_catalog__declare_archetype_and_modifiers__non_applicable_modifier_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Pure Service",
        "archetype": PURE_SERVICE,
        "modifiers": _pure_service_modifiers()
        + [{"modifier": "equipmentOwnership", "value": "rental"}],
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "equipmentOwnership" in _message(result)
    assert PURE_SERVICE in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []


def test_product_catalog__declare_archetype_and_modifiers__disallowed_value_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Managed SD-WAN",
        "archetype": MANAGED_HARDWARE,
        "modifiers": _managed_hardware_modifiers(install="sneaky"),
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "install" in _message(result)
    assert "sneaky" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []


@pytest.mark.parametrize(
    ("quantity_min", "quantity_max"),
    [(100, 10), (0, 50)],
)
def test_product_catalog__numeric_quantity_modifier_bounds__invalid_range_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
    quantity_min: int,
    quantity_max: int,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Managed SD-WAN",
        "archetype": MANAGED_HARDWARE,
        "modifiers": _managed_hardware_modifiers(
            quantity_min=quantity_min, quantity_max=quantity_max
        ),
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "quantitySeat" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []


def test_product_catalog__numeric_quantity_modifier_bounds__missing_bound_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    declarations = [
        {"modifier": "quantitySeat", "minimum": 1}
        if item["modifier"] == "quantitySeat"
        else item
        for item in _managed_hardware_modifiers()
    ]
    body = {
        "name": "Managed SD-WAN",
        "archetype": MANAGED_HARDWARE,
        "modifiers": declarations,
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "quantitySeat" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []


def test_product_catalog__declare_archetype_and_modifiers__registry_unavailable_fails_cleanly(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    registry.raises = _unavailable_error()
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Managed SD-WAN",
        "archetype": MANAGED_HARDWARE,
        "modifiers": _managed_hardware_modifiers(),
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "UpstreamUnavailable"
    assert "archetype and modifier registry" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert _audit_rows(dsql) == []
    assert dsql.tables.get("product_catalog_outbox", []) == []


@pytest.mark.parametrize(
    "code",
    [
        "Managed-Hardware-Service",
        "managed_hardware",
        "1shared",
        "managed hardware",
        "a" + "b" * 64,
    ],
)
def test_product_catalog__declare_archetype_and_modifiers__malformed_archetype_is_rejected_before_registry(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
    code: str,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {
        "name": "Managed SD-WAN",
        "archetype": code,
        "modifiers": _managed_hardware_modifiers(),
    }
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "archetype" in _message(result)
    assert "must match" in _message(result)
    assert registry.archetype_calls == []
    assert dsql.tables.get("product_specification", []) == []


def test_product_catalog__declare_archetype_and_modifiers__missing_modifiers_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    body = {"name": "Managed SD-WAN", "archetype": MANAGED_HARDWARE}
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body=body,
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "modifiers" in _message(result)
    assert dsql.tables.get("product_specification", []) == []
    assert registry.archetype_calls == []


def _modifier_views_without_install_value(value: str) -> tuple[ModifierView, ...]:
    views: list[ModifierView] = []
    for item in _modifier_views():
        if item.code == "install":
            views.append(
                ModifierView(
                    code=item.code,
                    status=item.status,
                    value_type=item.value_type,
                    allowed_values=tuple(v for v in item.allowed_values if v != value),
                )
            )
        else:
            views.append(item)
    return tuple(views)


def _patch_event(
    spec_id: str,
    body: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    merged = {"Content-Type": "application/merge-patch+json"}
    if headers:
        merged.update(headers)
    return make_api_event(
        method="PATCH", path=_item(spec_id), headers=merged, body=body
    )


def test_product_catalog__declaration_editable_while_draft__patch_draft_revalidated_and_stored(
    as_caller: Any, dsql: Any, vp: Any, registry: FakeServiceCatalogClient
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="draft",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    patch_modifiers = _managed_hardware_modifiers(install="pro")
    result = router.handler(_patch_event(spec_id, {"modifiers": patch_modifiers}), None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["archetype"] == MANAGED_HARDWARE
    assert body["modifiers"] == _sorted_modifiers(patch_modifiers)
    install = next(item for item in body["modifiers"] if item["modifier"] == "install")
    assert install["value"] == "pro"

    # Reading the version returns the stored declaration.
    read = router.handler(make_api_event(method="GET", path=_item(spec_id)), None)
    assert read["statusCode"] == 200
    assert _body(read)["modifiers"] == _sorted_modifiers(patch_modifiers)
    # Revalidation made at most two bounded GETs.
    assert len(registry.archetype_calls) == 1
    assert len(registry.modifier_calls) == 1


def test_product_catalog__declaration_editable_while_draft__patch_invalid_declaration_rejected_stored_unchanged(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="draft",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(
        _patch_event(
            spec_id,
            {"modifiers": _managed_hardware_modifiers(install="sneaky")},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "install" in _message(result)
    assert "sneaky" in _message(result)
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    install = next(item for item in row["modifiers"] if item["modifier"] == "install")
    assert install["value"] == "self"
    assert _audit_rows(dsql) == []
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []


@pytest.mark.parametrize("lifecycle_status", ["active", "retired"])
def test_product_catalog__declaration_editable_while_draft__active_or_retired_declaration_immutable(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
    lifecycle_status: str,
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status=lifecycle_status,
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(
        _patch_event(
            spec_id, {"modifiers": _managed_hardware_modifiers(install="pro")}
        ),
        None,
    )
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StateConflict"
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    install = next(item for item in row["modifiers"] if item["modifier"] == "install")
    assert install["value"] == "self"
    assert registry.archetype_calls == []
    assert _audit_rows(dsql) == []
    assert publisher.published == []


def test_product_catalog__declaration_editable_while_draft__patch_fails_closed_when_registry_unavailable(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    registry.raises = _unavailable_error()
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="draft",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(
        _patch_event(
            spec_id, {"modifiers": _managed_hardware_modifiers(install="pro")}
        ),
        None,
    )
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "UpstreamUnavailable"
    assert "archetype and modifier registry" in _message(result)
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    install = next(item for item in row["modifiers"] if item["modifier"] == "install")
    assert install["value"] == "self"
    assert _audit_rows(dsql) == []
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []


@pytest.mark.parametrize(
    ("payload", "field"),
    [({"archetype": None}, "archetype"), ({"modifiers": None}, "modifiers")],
)
def test_product_catalog__declaration_editable_while_draft__patch_null_declaration_field_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    registry: FakeServiceCatalogClient,
    payload: dict[str, Any],
    field: str,
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="draft",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(_patch_event(spec_id, payload), None)
    assert result["statusCode"] == 400
    assert field in _message(result)
    assert "null" in _message(result)
    assert registry.archetype_calls == []


def test_product_catalog__transitions_revalidate_declaration__draft_to_test_stale_is_409_stale_declaration(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    registry.archetypes[MANAGED_HARDWARE] = ArchetypeView(
        code=MANAGED_HARDWARE,
        status="active",
        applicable_modifiers=tuple(
            code for code in ALL_MODIFIER_CODES if code != "install"
        ),
        ponr_milestone="Service activated",
    )
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="draft",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(_patch_event(spec_id, {"lifecycleStatus": "test"}), None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StaleDeclaration"
    assert "install" in _message(result)
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["lifecycle_status"] == "draft"
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []
    assert _audit_rows(dsql) == []


def test_product_catalog__transitions_revalidate_declaration__activation_retired_archetype_is_409_stale_declaration(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    registry.archetypes[MANAGED_HARDWARE] = ArchetypeView(
        code=MANAGED_HARDWARE,
        status="retired",
        applicable_modifiers=ALL_MODIFIER_CODES,
        ponr_milestone="Service activated",
    )
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="test",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(_patch_event(spec_id, {"lifecycleStatus": "active"}), None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StaleDeclaration"
    assert MANAGED_HARDWARE in _message(result)
    assert "retired" in _message(result)
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["lifecycle_status"] == "test"
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []
    assert _audit_rows(dsql) == []


def test_product_catalog__transitions_revalidate_declaration__activation_removed_modifier_value_is_409_stale_declaration(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    registry.modifiers = _modifier_views_without_install_value("self")
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="test",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(_patch_event(spec_id, {"lifecycleStatus": "active"}), None)
    assert result["statusCode"] == 409
    assert _body(result)["reason"] == "StaleDeclaration"
    assert "install" in _message(result)
    assert "self" in _message(result)
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["lifecycle_status"] == "test"
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []
    assert _audit_rows(dsql) == []


def test_product_catalog__transitions_revalidate_declaration__registry_unavailable_is_503_state_unchanged(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    registry.raises = _unavailable_error()
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="test",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(_patch_event(spec_id, {"lifecycleStatus": "active"}), None)
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "UpstreamUnavailable"
    assert "archetype and modifier registry" in _message(result)
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["lifecycle_status"] == "test"
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []
    assert _audit_rows(dsql) == []


def test_product_catalog__transitions_revalidate_declaration__patch_to_fix_then_activation_publishes_one_event(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeServiceCatalogClient,
) -> None:
    registry.modifiers = _modifier_views_without_install_value("self")
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="test",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    # The stale declaration refuses activation first.
    stale = router.handler(_patch_event(spec_id, {"lifecycleStatus": "active"}), None)
    assert stale["statusCode"] == 409
    assert _body(stale)["reason"] == "StaleDeclaration"
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []

    # Patch the declaration to an allowed value.
    fixed = router.handler(
        _patch_event(
            spec_id, {"modifiers": _managed_hardware_modifiers(install="pro")}
        ),
        None,
    )
    assert fixed["statusCode"] == 200
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []

    # Activation now succeeds and publishes exactly one event.
    activated = router.handler(
        _patch_event(spec_id, {"lifecycleStatus": "active"}), None
    )
    assert activated["statusCode"] == 200
    assert _body(activated)["lifecycleStatus"] == "active"
    outbox_rows = dsql.tables.get("product_catalog_outbox", [])
    assert len(outbox_rows) == 1
    assert (
        outbox_rows[0]["payload"]["type"]
        == "galaxy.product-catalog.ProductSpecificationStateChangeEvent"
    )
    assert len(publisher.published) == 1
    assert publisher.published[0]["subject"] == spec_id


def test_product_catalog__declaration_changes_audited__modifier_change_records_prior_and_new_values(
    as_caller: Any, dsql: Any, vp: Any, registry: FakeServiceCatalogClient
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        lifecycle_status="draft",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers(install="self")),
    )
    result = router.handler(
        _patch_event(
            spec_id,
            {"modifiers": _managed_hardware_modifiers(install="pro")},
            headers={"X-Correlation-Id": "corr-9"},
        ),
        None,
    )
    assert result["statusCode"] == 200
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "productSpecification"
    assert row["entity_id"] == spec_id
    assert row["action"] == "updated"
    assert row["correlation_id"] == "corr-9"
    old_modifiers = json.loads(row["old_values"])["modifiers"]
    new_modifiers = json.loads(row["new_values"])["modifiers"]
    old_install = next(item for item in old_modifiers if item["modifier"] == "install")
    new_install = next(item for item in new_modifiers if item["modifier"] == "install")
    assert old_install["value"] == "self"
    assert new_install["value"] == "pro"


def test_product_catalog__declaration_editable_while_draft__fields_selection_exposes_declaration(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(
        dsql,
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers()),
    )
    event = make_api_event(
        method="GET",
        path=_item(spec_id),
        query_string="fields=name,archetype,modifiers",
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["id"] == spec_id
    assert body["href"] == _item(spec_id)
    assert body["name"] == "Spec A"
    assert body["archetype"] == MANAGED_HARDWARE
    assert body["modifiers"] == _sorted_modifiers(_managed_hardware_modifiers())
    assert "description" not in body
    assert "characteristics" not in body
    assert "serviceLinks" not in body


def test_product_catalog__declare_archetype_and_modifiers__collection_filterable_by_archetype(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    _seed_spec(
        dsql,
        name="Managed",
        family_key="family-managed",
        archetype=MANAGED_HARDWARE,
        modifiers=_sorted_modifiers(_managed_hardware_modifiers()),
    )
    _seed_spec(
        dsql,
        name="Pure",
        family_key="family-pure",
        archetype=PURE_SERVICE,
        modifiers=_sorted_modifiers(_pure_service_modifiers()),
    )
    event = make_api_event(
        method="GET", path=COLLECTION, query_string=f"archetype={PURE_SERVICE}"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    items = _body(result)
    assert len(items) == 1
    assert items[0]["archetype"] == PURE_SERVICE
    assert items[0]["name"] == "Pure"
    assert result["headers"]["x-total-count"] == "1"
    assert result["headers"]["x-result-count"] == "1"


@pytest.mark.parametrize("query_string", ["archetype=Pure_Service", "archetype="])
def test_product_catalog__declare_archetype_and_modifiers__invalid_archetype_filter_rejected(
    as_caller: Any, dsql: Any, query_string: str
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(method="GET", path=COLLECTION, query_string=query_string)
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InvalidInput"
    assert "archetype" in _message(result)


def test_product_catalog__declare_archetype_and_modifiers__legacy_row_without_declaration_reads_without_it(
    as_caller: Any, dsql: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed_spec(dsql, lifecycle_status="active")
    result = router.handler(make_api_event(method="GET", path=_item(spec_id)), None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert "archetype" not in body
    assert "modifiers" not in body
