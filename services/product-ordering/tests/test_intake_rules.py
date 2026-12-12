"""Unit tests for the intake rule configuration APIs (tasks 2.2 + 4.1).

Covers the verify lines: 201 + retrievable, ``403`` for a
customer-project-manager and ``401`` for no token, idempotent duplicate
creation, the fail-closed Cedar path, every save-time 400 case (asserting the
named field and that no rule row changed), the closed payloads (server-assigned
keys rejected naming the key), the TMF630 conventions (paging, headers,
``fields=``, filters, merge-patch) and the seeded default rule set read back
through the collection.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from conftest import FakeDSQL  # noqa: F401  (fixture type)
from galaxy_common.testing import make_api_event
from product_ordering_principals import ADMIN, ORDER_OPERATIONS, PM

from product_ordering import router, seed

BASE = "/tmf-api/productOrderingManagement/v5"
ROUTING = f"{BASE}/intakeRoutingRule"
CONTRACTED = f"{BASE}/contractedValueValidationRule"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _routing_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "@type": "IntakeRoutingRule",
        "name": "Priority orders stay transactional",
        "description": "Override rule.",
        "condition": [
            {"field": "itemCharacteristic.priorityOrder", "op": "eq", "value": True}
        ],
        "targetPath": "transactional",
        "enabled": True,
    }
    payload.update(overrides)
    return payload


def _contracted_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "@type": "ContractedValueValidationRule",
        "name": "Bandwidth matches the contracted bandwidth",
        "orderedValue": {
            "kind": "itemCharacteristic",
            "characteristicName": "bandwidth",
        },
        "contractedValue": {
            "kind": "agreementItemCharacteristic",
            "characteristicName": "bandwidth",
        },
        "comparison": "eq",
    }
    payload.update(overrides)
    return payload


def _create_event(
    path: str, payload: dict[str, Any], *, key: str = "key-1"
) -> dict[str, Any]:
    return make_api_event(
        method="POST", path=path, headers={"Idempotency-Key": key}, body=payload
    )


# ==========================================================================
# Create + retrieve (201, Location, retrievable)
# ==========================================================================


def test_create_routing_rule_201_and_retrievable(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ORDER_OPERATIONS)
    result = router.handler(_create_event(ROUTING, _routing_payload()), None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["id"] and body["href"] and body["@type"] == "IntakeRoutingRule"
    assert body["conditionVersion"] == "1.0"
    assert body["seeded"] is False
    assert result["headers"]["location"] == body["href"]
    get = router.handler(make_api_event(method="GET", path=body["href"]), None)
    assert get["statusCode"] == 200
    assert _body(get)["id"] == body["id"]
    # The acting identity is stamped (repudiation, T-17).
    assert body["createdBy"] == ORDER_OPERATIONS.subject


def test_create_contracted_value_rule_201_and_retrievable(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    result = router.handler(_create_event(CONTRACTED, _contracted_payload()), None)
    assert result["statusCode"] == 201
    body = _body(result)
    assert body["@type"] == "ContractedValueValidationRule"
    assert body["orderedValue"] == {
        "kind": "itemCharacteristic",
        "characteristicName": "bandwidth",
    }
    get = router.handler(
        make_api_event(method="GET", path=f"{CONTRACTED}/{body['id']}"), None
    )
    assert get["statusCode"] == 200


def test_create_without_priority_appends_after_the_max(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    first = router.handler(
        _create_event(ROUTING, _routing_payload(priority=3), key="k1"), None
    )
    assert _body(first)["priority"] == 3
    second = router.handler(
        _create_event(ROUTING, _routing_payload(name="next"), key="k2"), None
    )
    assert _body(second)["priority"] == 4


def test_get_unknown_rule_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(method="GET", path=f"{ROUTING}/{uuid.uuid4()}"), None
    )
    assert result["statusCode"] == 404


# ==========================================================================
# Authorization (T-1: fail closed)
# ==========================================================================


def test_customer_project_manager_cannot_configure_rules(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    """403 for a caller holding only the customer-project-manager role; no
    rule is changed."""
    as_caller(PM)
    vp.decision = "IMPLICIT_DENY"
    result = router.handler(_create_event(ROUTING, _routing_payload(), key="k1"), None)
    assert result["statusCode"] == 403
    assert dsql.tables.get("intake_routing_rule", []) == []
    patch = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{ROUTING}/{uuid.uuid4()}",
            headers={"Content-Type": "application/merge-patch+json"},
            body={"enabled": False},
        ),
        None,
    )
    assert patch["statusCode"] == 403


def test_missing_token_is_401() -> None:
    """No as_caller injection: the real handler-side authenticate runs."""
    event = make_api_event(method="POST", path=ROUTING, body=_routing_payload())
    result = router.handler(event, None)
    assert result["statusCode"] == 401
    body = json.loads(result["body"])
    assert body["code"] and body["reason"]


def test_vp_unavailable_is_503_fail_closed(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    vp.raises = RuntimeError("VP timeout")
    result = router.handler(_create_event(ROUTING, _routing_payload(), key="k1"), None)
    assert result["statusCode"] == 503
    assert dsql.tables.get("intake_routing_rule", []) == []


def test_reads_are_auth_only_no_cedar_call(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(PM)
    result = router.handler(make_api_event(method="GET", path=ROUTING), None)
    assert result["statusCode"] == 200
    assert vp.calls == []


# ==========================================================================
# Idempotency
# ==========================================================================


def test_duplicate_rule_creation_is_idempotent(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    first = router.handler(
        _create_event(ROUTING, _routing_payload(), key="key-1"), None
    )
    assert first["statusCode"] == 201
    second = router.handler(
        _create_event(ROUTING, _routing_payload(), key="key-1"), None
    )
    assert second["statusCode"] == 201
    assert _body(second)["id"] == _body(first)["id"]
    assert len(dsql.tables.get("intake_routing_rule", [])) == 1


def test_create_without_idempotency_key_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    event = make_api_event(method="POST", path=ROUTING, body=_routing_payload())
    result = router.handler(event, None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "MissingIdempotencyKey"


# ==========================================================================
# Save-time validation — routing rules (task 2.2)
# ==========================================================================


@pytest.mark.parametrize(
    ("payload", "named"),
    [
        (
            _routing_payload(
                condition=[{"field": "unknownField", "op": "eq", "value": 1}]
            ),
            "unknownField",
        ),
        (
            _routing_payload(
                condition=[{"field": "siteCount", "op": "neq", "value": 1}]
            ),
            "neq",
        ),
        (
            _routing_payload(
                condition=[{"field": "siteCount", "op": "gt", "value": "ten"}]
            ),
            "siteCount",
        ),
        (
            _routing_payload(
                condition=[{"field": "siteCount", "op": "in", "value": 3}]
            ),
            "siteCount",
        ),
        (
            _routing_payload(
                condition=[{"field": "siteCount", "op": "between", "value": [1, 2, 3]}]
            ),
            "siteCount",
        ),
        (
            _routing_payload(
                condition=[
                    {"field": "productSpecification.id", "op": "gt", "value": "ps-1"}
                ]
            ),
            "productSpecification.id",
        ),
        (_routing_payload(targetPath="whatever"), "targetPath"),
    ],
)
def test_invalid_routing_rule_is_400_naming_the_field_and_rule_set_unchanged(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    payload: dict[str, Any],
    named: str,
) -> None:
    as_caller(ADMIN)
    # An existing rule is in place — the rule set must be unchanged.
    existing = router.handler(
        _create_event(ROUTING, _routing_payload(priority=1), key="existing"), None
    )
    assert existing["statusCode"] == 201
    result = router.handler(_create_event(ROUTING, payload, key="bad"), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    assert named in error["message"]
    # No rule row changed: still exactly the one pre-existing rule.
    assert len(dsql.tables.get("intake_routing_rule", [])) == 1


@pytest.mark.parametrize(
    "key",
    [
        "id",
        "href",
        "seeded",
        "conditionVersion",
        "createdBy",
        "createdAt",
        "updatedBy",
        "updatedAt",
        "unknownKey",
    ],
)
def test_server_assigned_keys_are_400_naming_the_key(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any, key: str
) -> None:
    """T-6 closed payload: a server-managed key is rejected naming the key."""
    as_caller(ADMIN)
    payload = _routing_payload()
    payload[key] = "x"
    result = router.handler(_create_event(ROUTING, payload, key="k1"), None)
    assert result["statusCode"] == 400
    assert key in _body(result)["message"]
    assert dsql.tables.get("intake_routing_rule", []) == []


# ==========================================================================
# Save-time validation — contracted-value rules (task 2.2)
# ==========================================================================


@pytest.mark.parametrize(
    ("payload", "named"),
    [
        (
            _contracted_payload(
                orderedValue={"kind": "itemQuantityy"},
                contractedValue={"kind": "agreementItemQuantity"},
            ),
            "orderedValue.kind",
        ),
        (
            _contracted_payload(
                orderedValue={"kind": "itemQuantity"},
                contractedValue={"kind": "agreementItemQuantitty"},
            ),
            "contractedValue.kind",
        ),
        (
            _contracted_payload(
                orderedValue={"kind": "itemQuantity"},
                contractedValue={"kind": "agreementPeriodEnd"},
            ),
            "pairing",
        ),
        (
            _contracted_payload(
                orderedValue={"kind": "itemCharacteristic"},
                contractedValue={"kind": "agreementItemCharacteristic"},
            ),
            "characteristicName",
        ),
        (
            _contracted_payload(
                orderedValue={
                    "kind": "itemCharacteristic",
                    "characteristicName": "bandwidth",
                },
                contractedValue={
                    "kind": "agreementItemCharacteristic",
                    "characteristicName": "other",
                },
            ),
            "mismatch",
        ),
        (_contracted_payload(comparison="equals"), "comparison"),
    ],
)
def test_invalid_validation_rule_is_400_naming_the_field(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    moto_table: Any,
    payload: dict[str, Any],
    named: str,
) -> None:
    as_caller(ADMIN)
    result = router.handler(_create_event(CONTRACTED, payload, key="bad"), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InvalidInput"
    assert named in error["message"]
    assert dsql.tables.get("contracted_value_validation_rule", []) == []


# ==========================================================================
# Patch (merge-patch, closed allowlist, null rejection)
# ==========================================================================


def test_patch_disables_a_rule(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    created = router.handler(_create_event(ROUTING, _routing_payload(), key="k1"), None)
    rule_id = _body(created)["id"]
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{ROUTING}/{rule_id}",
            headers={"Content-Type": "application/merge-patch+json"},
            body={"enabled": False},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["enabled"] is False


def test_patch_rethresholds_the_site_count_rule(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    created = router.handler(_create_event(ROUTING, _routing_payload(), key="k1"), None)
    rule_id = _body(created)["id"]
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{ROUTING}/{rule_id}",
            body={"condition": [{"field": "siteCount", "op": "gt", "value": 20}]},
        ),
        None,
    )
    assert result["statusCode"] == 200
    assert _body(result)["condition"] == [
        {"field": "siteCount", "op": "gt", "value": 20}
    ]


@pytest.mark.parametrize(
    "key", ["id", "href", "seeded", "conditionVersion", "createdAt"]
)
def test_patch_server_assigned_keys_are_400_naming_the_key(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any, key: str
) -> None:
    as_caller(ADMIN)
    created = router.handler(_create_event(ROUTING, _routing_payload(), key="k1"), None)
    rule_id = _body(created)["id"]
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{ROUTING}/{rule_id}",
            body={key: "x"},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert key in _body(result)["message"]


def test_patch_null_value_is_400(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    created = router.handler(_create_event(ROUTING, _routing_payload(), key="k1"), None)
    rule_id = _body(created)["id"]
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{ROUTING}/{rule_id}",
            body={"description": None},
        ),
        None,
    )
    assert result["statusCode"] == 400
    assert "description" in _body(result)["message"]


def test_patch_unknown_rule_is_404(as_caller: Any, dsql: Any, vp: Any) -> None:
    as_caller(ADMIN)
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{ROUTING}/{uuid.uuid4()}",
            body={"enabled": False},
        ),
        None,
    )
    assert result["statusCode"] == 404


# ==========================================================================
# TMF630 conventions: paging, headers, fields=, filters
# ==========================================================================


def test_list_paging_and_headers(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    for index in range(3):
        router.handler(
            _create_event(
                ROUTING, _routing_payload(name=f"rule-{index}"), key=f"k{index}"
            ),
            None,
        )
    result = router.handler(
        make_api_event(method="GET", path=ROUTING, query_string="offset=0&limit=2"),
        None,
    )
    assert result["statusCode"] == 200
    assert result["headers"]["x-total-count"] == "3"
    assert result["headers"]["x-result-count"] == "2"
    assert len(_body(result)) == 2


def test_list_fields_selection_and_unknown_attribute(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    router.handler(_create_event(ROUTING, _routing_payload(), key="k1"), None)
    result = router.handler(
        make_api_event(
            method="GET", path=ROUTING, query_string="fields=id,name,enabled"
        ),
        None,
    )
    assert result["statusCode"] == 200
    item = _body(result)[0]
    assert set(item) == {"id", "href", "@type", "name", "enabled"}
    bad = router.handler(
        make_api_event(method="GET", path=ROUTING, query_string="fields=bogus"), None
    )
    assert bad["statusCode"] == 400
    assert "bogus" in _body(bad)["message"]


def test_list_enabled_and_target_path_filters(
    as_caller: Any, dsql: Any, vp: Any, moto_table: Any
) -> None:
    as_caller(ADMIN)
    router.handler(
        _create_event(
            ROUTING, _routing_payload(name="a", targetPath="transactional"), key="k1"
        ),
        None,
    )
    router.handler(
        _create_event(
            ROUTING, _routing_payload(name="b", targetPath="agreement"), key="k2"
        ),
        None,
    )
    by_path = router.handler(
        make_api_event(method="GET", path=ROUTING, query_string="targetPath=agreement"),
        None,
    )
    assert [item["name"] for item in _body(by_path)] == ["b"]
    disabled = router.handler(
        make_api_event(method="GET", path=ROUTING, query_string="enabled=false"), None
    )
    assert _body(disabled) == []
    bad_filter = router.handler(
        make_api_event(method="GET", path=ROUTING, query_string="targetPath=other"),
        None,
    )
    assert bad_filter["statusCode"] == 400


# ==========================================================================
# The shipped default rule set (task 1.2 verify — collection read)
# ==========================================================================


def test_default_rule_set_readable_through_the_collection(
    as_caller: Any, dsql: Any, vp: Any
) -> None:
    as_caller(ADMIN)
    seed.seed(dsql)
    result = router.handler(make_api_event(method="GET", path=ROUTING), None)
    assert result["statusCode"] == 200
    rules = _body(result)
    assert len(rules) == 5
    assert result["headers"]["x-total-count"] == "5"
    # Stored evaluation order: priority ascending.
    assert [rule["priority"] for rule in rules] == [1, 2, 3, 4, 5]
    site_count = next(
        rule
        for rule in rules
        if rule["name"] == "More than ten sites requires the agreement path"
    )
    assert site_count["condition"] == [{"field": "siteCount", "op": "gt", "value": 10}]
    assert site_count["seeded"] is True
    assert site_count["targetPath"] == "agreement"
    assert site_count["conditionVersion"] == "1.0"

    validation = router.handler(make_api_event(method="GET", path=CONTRACTED), None)
    assert validation["statusCode"] == 200
    assert len(_body(validation)) == 2
