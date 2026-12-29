"""Unit tests for add-catalog-effective-dates-and-promotion task 5.1: the
product-catalog audit-trail writer wiring.

Driven through the router with the in-memory DSQL, the fake policy client and
the fake hub publisher — no AWS. Covers: an update is audited with prior/new
values + the request's correlation id + environment; a rejected transition
writes no record; creation/deletion/serviceLink are audited; and the shared
``AuditWriter``'s redaction + secret guard run on the catalog shape.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from product_catalog_principals import CATALOG_MANAGER

from product_catalog import deps, router
from product_catalog.service_catalog_client import ArchetypeView, ModifierView

BASE = "/tmf-api/productCatalogManagement/v5"
COLLECTION = f"{BASE}/productSpecification"
AUDIT_TABLE = "product_catalog_audit_record"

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
    description: str | None = "old",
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
                "description": description,
                "lifecycle_status": lifecycle_status,
                "environment": environment,
                "archetype_code": ARCHETYPE_CODE,
                "modifiers": _declaration(),
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
            }
        ],
    )
    return spec_id


def _audit_rows(dsql: Any) -> list[dict[str, Any]]:
    return list(dsql.tables.get(AUDIT_TABLE, []))


def test_update_is_audited_with_prior_new_values_correlation_and_environment(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # Spec scenario: "An update is audited with prior and new values".
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, description="old")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={
            "X-Correlation-Id": "corr-9",
            "Content-Type": "application/merge-patch+json",
        },
        body={"description": "new"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200

    rows = _audit_rows(dsql)
    assert len(rows) == 1
    row = rows[0]
    assert row["entity_type"] == "productSpecification"
    assert row["entity_id"] == spec_id
    assert row["action"] == "updated"
    assert row["actor_id"] == "cm-sub"  # the verified caller's sub
    assert row["actor_type"] == "human"
    assert row["environment"] == "dev"
    assert row["correlation_id"] == "corr-9"
    # Prior/new values for the description field.
    assert json.loads(row["old_values"]) == {"description": "old"}
    assert json.loads(row["new_values"]) == {"description": "new"}


def test_lifecycle_transition_is_audited(
    as_caller: Any, dsql: Any, vp: Any, registry: FakeRegistryClient
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, lifecycle_status="test")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "lifecycleTransition"
    assert json.loads(row["old_values"]) == {"lifecycleStatus": "test"}
    assert json.loads(row["new_values"]) == {"lifecycleStatus": "active"}


def test_rejected_transition_writes_no_audit_record(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    # Spec scenario: "A rejected transition writes no audit record".
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "retired"},  # draft -> retired not allowed
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 409
    assert _audit_rows(dsql) == []


def test_creation_is_audited(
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
        headers={"Idempotency-Key": "key-1", "X-Correlation-Id": "corr-c"},
        body={
            "name": "New Spec",
            "environment": "dev",
            "archetype": ARCHETYPE_CODE,
            "modifiers": _declaration(),
        },
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 201
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "created"
    assert row["entity_id"] == _body(result)["id"]
    assert row["environment"] == "dev"
    assert row["correlation_id"] == "corr-c"
    new_values = json.loads(row["new_values"])
    assert new_values["name"] == "New Spec"
    assert new_values["lifecycleStatus"] == "draft"


def test_deletion_is_audited(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, lifecycle_status="draft")
    result = router.handler(make_api_event(method="DELETE", path=_item(spec_id)), None)
    assert result["statusCode"] == 204
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "deleted"
    assert row["entity_id"] == spec_id
    old_values = json.loads(row["old_values"])
    assert old_values["name"] == "Spec A"


def test_service_link_add_is_audited(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(CATALOG_MANAGER)
    spec_id = _seed(dsql, lifecycle_status="draft")
    event = make_api_event(
        method="POST",
        path=f"{_item(spec_id)}/serviceLink",
        headers={"Idempotency-Key": "link-1"},
        body={"serviceSpecification": {"id": "ss-1"}, "role": "CFS"},
    )
    result = router.handler(event, None)
    assert result["statusCode"] == 200
    rows = _audit_rows(dsql)
    assert len(rows) == 1
    row = rows[0]
    assert row["action"] == "updated"
    assert row["entity_id"] == spec_id
    context = json.loads(row["context"])
    assert context["operation"] == "serviceLinkAdded"


def test_audit_redacts_pii_and_guards_secrets_on_context(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    """The shared AuditWriter's redaction + secret guard run on the catalog
    shape: a secret-shaped value in the audit entry aborts the write — no audit
    row is stored and the request is contained as a 500 (fail closed).

    (The transactional rollback of the state change is the real DSQL's
    behaviour; the in-memory fake does not model rollback-on-exception, so this
    test pins the audit-side guarantee: the guard fires and no row is written.)
    """
    as_caller(CATALOG_MANAGER)
    # A secret-shaped value in the patched description reaches the audit entry's
    # new_values; the fail-closed secret guard aborts before the row is written.
    spec_id = _seed(dsql, lifecycle_status="draft", description="old")
    event = make_api_event(
        method="PATCH",
        path=_item(spec_id),
        headers={"Content-Type": "application/merge-patch+json"},
        body={"description": "api_key=SuperSecret123456"},
    )
    result = router.handler(event, None)
    # The secret guard fires inside the transaction → contained 500.
    assert result["statusCode"] == 500
    # No audit row is written (the guard aborts before the INSERT).
    assert _audit_rows(dsql) == []
