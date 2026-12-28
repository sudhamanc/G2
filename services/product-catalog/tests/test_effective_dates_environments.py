"""Unit tests for add-catalog-effective-dates-and-promotion task 4.1:
effective dates, environments and the Cedar context wiring (product-catalog).

Driven through the router with the in-memory DSQL, the fake policy client and
the fake hub publisher — no AWS. Covers the four effective-date scenarios, the
four environment scenarios, the activation gate (409 ``NotYetEffective`` naming
the date, state unchanged, no event), the pre-read validation order and the
immutable ``environment``.

The dev-only 403s are the Cedar forbid's job (policy text, task 9.1); these
tests pin the **application side**: the handler attaches ``context.environment``
on every authoring evaluation (create → the payload's environment; patch /
serviceLink / delete → a read-only pre-read of the stored version's environment)
and a Cedar deny maps to a 403 with nothing changed.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from product_catalog_principals import CATALOG_MANAGER, PM

from product_catalog import deps, router
from product_catalog.service_catalog_client import ArchetypeView, ModifierView

BASE = "/tmf-api/productCatalogManagement/v5"
COLLECTION = f"{BASE}/productSpecification"

#: A valid declaration for the registry fake (add-archetype-registry task 6.5).
ARCHETYPE_CODE = "managed-hardware-service"


def _declaration() -> list[dict[str, Any]]:
    return [
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "install", "value": "self"},
    ]


def _archetype_view() -> ArchetypeView:
    return ArchetypeView(
        code=ARCHETYPE_CODE,
        status="active",
        applicable_modifiers=("delivery", "install"),
        ponr_milestone="Service activated",
    )


def _modifier_views() -> tuple[ModifierView, ...]:
    return (
        ModifierView(
            code="delivery",
            status="active",
            value_type="enumerated",
            allowed_values=("onNet", "offNet", "partner", "external"),
        ),
        ModifierView(
            code="install",
            status="active",
            value_type="enumerated",
            allowed_values=("self", "pro", "takeover", "none"),
        ),
    )


class FakeRegistryClient:
    """Registry fake supplying the views the declaration validation reads."""

    def get_archetype(
        self,
        code: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ArchetypeView | None:
        if code == ARCHETYPE_CODE:
            return _archetype_view()
        return None

    def list_active_modifiers(
        self,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ModifierView, ...]:
        return _modifier_views()


@pytest.fixture
def registry() -> FakeRegistryClient:
    client = FakeRegistryClient()
    deps.set_service_catalog_client(client)
    return client


def _item(id_: str) -> str:
    return f"{COLLECTION}/{id_}"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _seed(
    dsql: Any,
    *,
    name: str = "Spec A",
    lifecycle_status: str = "draft",
    family_key: str = "family-a",
    version_number: int = 1,
    environment: str = "dev",
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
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
                "environment": environment,
                "valid_from": valid_from,
                "valid_to": valid_to,
                "archetype_code": ARCHETYPE_CODE,
                "modifiers": _declaration(),
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
            }
        ],
    )
    return spec_id


class DevOnlyForbidPolicyClient:
    """Simulates the dev-only ``has``-guarded Cedar forbid (task 9.1): an
    authoring evaluation is denied unless ``context.environment == "dev"``.

    This pins the application side of TM-01 — the handler attaches the
    environment key and a non-dev evaluation denies — without the deployed
    policy store.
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
        self.calls.append({"action": action, "resource": resource, "context": context})
        environment = (context.get("environment") or {}).get("string")
        if environment != "dev":
            return IsAuthorizedResult(decision="EXPLICIT_DENY")
        return IsAuthorizedResult(decision="ALLOW")


@pytest.fixture
def forbid_vp(monkeypatch: pytest.MonkeyPatch) -> DevOnlyForbidPolicyClient:
    client = DevOnlyForbidPolicyClient()
    deps.set_vp_client(client)
    return client


# ==========================================================================
# Effective dates (4 scenarios)
# ==========================================================================


def test_effective_dates_set_at_creation_and_readable(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeRegistryClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    future = datetime.now(UTC) + timedelta(days=7)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "Spec",
            "validFrom": future.isoformat(),
            "archetype": ARCHETYPE_CODE,
            "modifiers": _declaration(),
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["validFrom"] == future.isoformat()
    assert "validTo" not in body  # absent = unbounded
    # Reading the version returns the same validFrom and no validTo.
    fetched = router.handler(make_api_event(method="GET", path=_item(body["id"])), None)
    assert _body(fetched)["validFrom"] == future.isoformat()
    assert "validTo" not in _body(fetched)


def test_contradictory_effective_window_rejected_400(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeRegistryClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "Spec",
            "validFrom": "2027-03-01T00:00:00Z",
            "validTo": "2027-02-01T00:00:00Z",
            "archetype": ARCHETYPE_CODE,
            "modifiers": _declaration(),
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["code"] and error["reason"]
    # No version is created.
    assert dsql.tables.get("product_specification", []) == []


def test_effective_dates_cannot_change_once_active(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(
        dsql,
        lifecycle_status="active",
        valid_from=datetime(2026, 1, 1, tzinfo=UTC),
    )
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"validTo": "2027-01-01T00:00:00Z"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    # The stored effective dates are unchanged.
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row.get("valid_to") is None


def test_effective_dates_editable_while_draft(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(
        dsql,
        lifecycle_status="draft",
        valid_from=datetime(2026, 6, 1, tzinfo=UTC),
    )
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"validTo": "2026-12-01T00:00:00Z"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    body = _body(result)
    assert body["validTo"] == "2026-12-01T00:00:00+00:00"
    # All other fields are unchanged (name preserved).
    assert body["name"] == "Spec A"
    # A date edit is not a transition — no event.
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []


# ==========================================================================
# Activation gate (test → active with a future validFrom)
# ==========================================================================


def test_activation_before_valid_from_refused_409(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeRegistryClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    future = datetime.now(UTC) + timedelta(days=7)
    spec_id = _seed(dsql, lifecycle_status="test", valid_from=future)
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    error = _body(result)
    assert error["reason"] == "NotYetEffective"
    # The message names the validFrom date.
    assert future.strftime("%Y") in error["message"]
    # State remains test; no event published.
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["lifecycle_status"] == "test"
    assert dsql.tables.get("product_catalog_outbox", []) == []
    assert publisher.published == []


def test_activation_after_valid_from_succeeds(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    registry: FakeRegistryClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    past = datetime.now(UTC) - timedelta(hours=1)
    spec_id = _seed(dsql, lifecycle_status="test", valid_from=past)
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    assert _body(result)["lifecycleStatus"] == "active"
    # Exactly one state-change event with state active.
    outbox_rows = dsql.tables.get("product_catalog_outbox", [])
    assert len(outbox_rows) == 1
    assert (
        outbox_rows[0]["payload"]["data"]["event"]["productSpecification"][
            "lifecycleStatus"
        ]
        == "active"
    )


def test_activation_without_valid_from_is_unbounded(
    as_caller: Any, dsql: Any, vp: Any, registry: FakeRegistryClient
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, lifecycle_status="test", valid_from=None)
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200


# ==========================================================================
# Environments (4 scenarios)
# ==========================================================================


def test_created_version_defaults_to_dev(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    registry: FakeRegistryClient,
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "Spec",
            "archetype": ARCHETYPE_CODE,
            "modifiers": _declaration(),
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    assert _body(result)["environment"] == "dev"
    fetched = router.handler(
        make_api_event(method="GET", path=_item(_body(result)["id"])), None
    )
    assert _body(fetched)["environment"] == "dev"


def test_direct_authoring_in_prod_is_forbidden_403(
    as_caller: Any, dsql: Any, forbid_vp: DevOnlyForbidPolicyClient, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "Spec",
            "environment": "prod",
            "archetype": ARCHETYPE_CODE,
            "modifiers": _declaration(),
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 403
    # No version is created.
    assert dsql.tables.get("product_specification", []) == []
    # The authoring evaluation carried context.environment == "prod".
    assert forbid_vp.calls
    assert forbid_vp.calls[0]["context"]["environment"] == {"string": "prod"}


def test_direct_edits_of_a_promoted_version_are_forbidden_403(
    as_caller: Any, dsql: Any, forbid_vp: DevOnlyForbidPolicyClient
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, lifecycle_status="draft", environment="test")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"description": "changed"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 403
    # The stored version is unchanged.
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["description"] == "desc"
    # The pre-read attached the stored version's environment (test).
    assert forbid_vp.calls
    assert forbid_vp.calls[0]["context"]["environment"] == {"string": "test"}


def test_collection_filterable_by_environment(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    _seed(dsql, name="Dev", family_key="f-dev", environment="dev")
    _seed(dsql, name="Test", family_key="f-test", environment="test")
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="environment=dev"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    items = _body(result)
    assert all(item["environment"] == "dev" for item in items)
    assert {item["name"] for item in items} == {"Dev"}


def test_environment_filter_rejects_invalid_value(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="GET", path=COLLECTION, query_string="environment=staging"
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400


def test_environment_is_immutable_on_patch(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, lifecycle_status="draft", environment="dev")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"environment": "test"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert "environment" in _body(result)["message"]


def test_create_rejects_non_enum_environment(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": "key-1"},
        body={
            "name": "Spec",
            "environment": "staging",
            "archetype": ARCHETYPE_CODE,
            "modifiers": _declaration(),
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400


# ==========================================================================
# Pre-read validation order + wrapper missing-key 503
# ==========================================================================


def test_patch_unknown_id_prereads_dev_then_404(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # The pre-read of an unknown id reads "dev" (so authorize passes) and the
    # transactional load 404s — the pre-read never reveals existence.
    as_caller(CATALOG_MANAGER)
    event = make_api_event(
        method="PATCH",
        path=_item(str(uuid.uuid4())),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"description": "x"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 404
    # authorize was called with the "dev" constant (the pre-read of an unknown id).
    assert vp.calls
    assert vp.calls[0]["context"]["environment"] == {"string": "dev"}


def test_patch_unauthorized_unknown_id_is_403_not_404(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # sr-1 preserved: authorize runs before the load, so an unauthorized caller
    # gets 403 even for an unknown id (the pre-read reads "dev", authorize denies).
    as_caller(PM)
    vp.decision = "EXPLICIT_DENY"
    event = make_api_event(
        method="PATCH",
        path=_item(str(uuid.uuid4())),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"description": "x"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 403


def test_invalid_fields_rejected_after_preread_before_mutation(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    # Validation order: pre-read → fields= (400) → authorize → load. An invalid
    # fields= is a 400 and the mutation is NOT applied.
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        query_string="fields=bogus",
        headers={"Content-Type": "application/merge-patch+json"},
        body={"description": "x"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    row = next(r for r in dsql.tables["product_specification"] if r["id"] == spec_id)
    assert row["description"] == "desc"  # unchanged
    assert publisher.published == []
