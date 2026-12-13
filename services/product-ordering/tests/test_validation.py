"""Unit tests for the contracted-value validation (task 3.2).

Covers the verify line: over-quantity, date-outside-term, fully-contracted
accept (passing checks recorded), missing agreement item, type mismatch
(fail closed) and multi-violation enumeration.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_ordering import validation
from product_ordering.agreement import Agreement


def _agreement_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": "agr-1",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1"}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": "ps-1"},
                "quantity": 5,
                "productCharacteristic": [
                    {"name": "bandwidthMbps", "value": 100},
                ],
            }
        ],
    }
    payload.update(overrides)
    return payload


def _agreement(**overrides: Any) -> Agreement:
    return Agreement.model_validate(_agreement_payload(**overrides))


def _order(**overrides: Any) -> dict[str, Any]:
    order: dict[str, Any] = {
        "requestedCompletionDate": "2027-03-01T00:00:00Z",
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "quantity": 3,
                "product": {
                    "productSpecification": {"id": "ps-1"},
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "value": 100},
                    ],
                },
            }
        ],
    }
    order.update(overrides)
    return order


def _quantity_rule(**overrides: Any) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "id": "cvr-item-quantity",
        "name": "Ordered quantity within contracted quantity",
        "ordered_value": {"kind": "itemQuantity"},
        "contracted_value": {"kind": "agreementItemQuantity"},
        "comparison": "lte",
    }
    rule.update(overrides)
    return rule


def _date_rule(**overrides: Any) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "id": "cvr-completion-date",
        "name": "Requested completion within the agreement period",
        "ordered_value": {"kind": "requestedCompletionDate"},
        "contracted_value": {"kind": "agreementPeriodEnd"},
        "comparison": "lte",
    }
    rule.update(overrides)
    return rule


# ==========================================================================
# Over-quantity rejection (enumerated)
# ==========================================================================


def test_over_quantity_is_rejected_enumerating_both_values() -> None:
    order = _order()
    order["productOrderItem"][0]["quantity"] = 8
    with pytest.raises(TmfApiError) as excinfo:
        validation.validate_contracted_values(
            order=order, agreement=_agreement(), rules=[_quantity_rule()]
        )
    error = excinfo.value
    assert error.kind is TmfErrorKind.VALIDATION
    assert error.reason == "ContractedValueViolation"
    message = error.message or ""
    assert "productOrderItem[0]" in message
    assert "ps-1" in message
    assert "8" in message  # the ordered value
    assert "5" in message  # the contracted value


def test_within_quantity_passes_and_records_the_check() -> None:
    results = validation.validate_contracted_values(
        order=_order(), agreement=_agreement(), rules=[_quantity_rule()]
    )
    assert results["agreementId"] == "agr-1"
    assert results["validatedAt"]
    assert len(results["checks"]) == 1
    check = results["checks"][0]
    assert check["outcome"] == "pass"
    assert check["ruleId"] == "cvr-item-quantity"
    assert check["itemId"] == "1"
    assert check["field"] == "quantity"
    assert check["orderedValue"] == 3
    assert check["contractedValue"] == 5


# ==========================================================================
# Date-outside-term rejection
# ==========================================================================


def test_date_outside_term_is_rejected() -> None:
    order = _order(requestedCompletionDate="2027-09-15T00:00:00Z")
    with pytest.raises(TmfApiError) as excinfo:
        validation.validate_contracted_values(
            order=order, agreement=_agreement(), rules=[_date_rule()]
        )
    error = excinfo.value
    assert error.reason == "ContractedValueViolation"
    message = error.message or ""
    assert "2027-09-15" in message  # the ordered date
    assert "2027-06-30" in message  # the contracted term end


def test_date_within_term_passes() -> None:
    results = validation.validate_contracted_values(
        order=_order(), agreement=_agreement(), rules=[_date_rule()]
    )
    assert len(results["checks"]) == 1
    assert results["checks"][0]["field"] == "requestedCompletionDate"


# ==========================================================================
# Fully-contracted accept (all rules pass, results recorded)
# ==========================================================================


def test_fully_contracted_order_records_every_passing_check() -> None:
    characteristic_rule = {
        "id": "cvr-bandwidth",
        "name": "Bandwidth matches the contracted bandwidth",
        "ordered_value": {
            "kind": "itemCharacteristic",
            "characteristicName": "bandwidthMbps",
        },
        "contracted_value": {
            "kind": "agreementItemCharacteristic",
            "characteristicName": "bandwidthMbps",
        },
        "comparison": "eq",
    }
    results = validation.validate_contracted_values(
        order=_order(),
        agreement=_agreement(),
        rules=[_quantity_rule(), _date_rule(), characteristic_rule],
    )
    assert len(results["checks"]) == 3
    assert all(check["outcome"] == "pass" for check in results["checks"])
    characteristic_check = next(
        check for check in results["checks"] if check["field"] == "characteristic"
    )
    assert characteristic_check["characteristicName"] == "bandwidthMbps"


# ==========================================================================
# Missing agreement item (D16)
# ==========================================================================


def test_order_item_without_a_matching_agreement_item_is_a_violation() -> None:
    order = _order()
    order["productOrderItem"][0]["product"]["productSpecification"] = {"id": "ps-9"}
    with pytest.raises(TmfApiError) as excinfo:
        validation.validate_contracted_values(
            order=order, agreement=_agreement(), rules=[_quantity_rule()]
        )
    message = excinfo.value.message or ""
    assert "ps-9" in message
    assert "no contracted item" in message


# ==========================================================================
# Type mismatch (fail closed — never a silent pass)
# ==========================================================================


def test_type_mismatched_values_are_violations() -> None:
    """An incomparable pair (string vs number) is a violation — the order is
    rejected, never silently passed."""
    order = _order()
    order["productOrderItem"][0]["quantity"] = "three"
    with pytest.raises(TmfApiError) as excinfo:
        validation.validate_contracted_values(
            order=order, agreement=_agreement(), rules=[_quantity_rule()]
        )
    assert excinfo.value.reason == "ContractedValueViolation"


def test_missing_ordered_value_is_a_violation() -> None:
    order = _order()
    del order["productOrderItem"][0]["quantity"]
    with pytest.raises(TmfApiError) as excinfo:
        validation.validate_contracted_values(
            order=order, agreement=_agreement(), rules=[_quantity_rule()]
        )
    assert "carries no ordered value" in (excinfo.value.message or "")


def test_missing_contracted_value_is_a_violation() -> None:
    agreement = _agreement(
        agreementItem=[{"id": "ai-1", "productSpecification": {"id": "ps-1"}}]
    )
    with pytest.raises(TmfApiError) as excinfo:
        validation.validate_contracted_values(
            order=_order(), agreement=agreement, rules=[_quantity_rule()]
        )
    assert "no contracted value" in (excinfo.value.message or "")


# ==========================================================================
# Multi-violation enumeration
# ==========================================================================


def test_all_violations_are_enumerated() -> None:
    order = _order(requestedCompletionDate="2027-09-15T00:00:00Z")
    order["productOrderItem"][0]["quantity"] = 8
    order["productOrderItem"].append(
        {
            "id": "2",
            "action": "add",
            "quantity": 2,
            "product": {"productSpecification": {"id": "ps-9"}},
        }
    )
    with pytest.raises(TmfApiError) as excinfo:
        validation.validate_contracted_values(
            order=order,
            agreement=_agreement(),
            rules=[_quantity_rule(), _date_rule()],
        )
    message = excinfo.value.message or ""
    # The over-quantity, the missing agreement item AND the date violation.
    assert "8" in message and "5" in message
    assert "ps-9" in message
    assert "2027-09-15" in message
    assert message.count("does not satisfy") + message.count("no contracted item") >= 2


# ==========================================================================
# Comparison operators
# ==========================================================================


@pytest.mark.parametrize(
    ("comparison", "ordered", "contracted", "holds"),
    [
        ("lte", 5, 5, True),
        ("lte", 6, 5, False),
        ("gte", 5, 5, True),
        ("gte", 4, 5, False),
        ("eq", 5, 5, True),
        ("eq", 4, 5, False),
    ],
)
def test_comparison_semantics(
    comparison: str, ordered: Any, contracted: Any, holds: bool
) -> None:
    agreement = _agreement(
        agreementItem=[
            {
                "id": "ai-1",
                "productSpecification": {"id": "ps-1"},
                "quantity": contracted,
            }
        ]
    )
    order = _order()
    order["productOrderItem"][0]["quantity"] = ordered
    rules = [_quantity_rule(comparison=comparison)]
    if holds:
        results = validation.validate_contracted_values(
            order=order, agreement=agreement, rules=rules
        )
        assert len(results["checks"]) == 1
    else:
        with pytest.raises(TmfApiError):
            validation.validate_contracted_values(
                order=order, agreement=agreement, rules=rules
            )


@pytest.mark.parametrize(
    ("comparison", "ordered", "contracted", "holds"),
    [
        ("between", 5, [4, 6], True),
        ("between", 7, [4, 6], False),
        ("in", 5, [4, 5, 6], True),
        ("in", 7, [4, 5, 6], False),
    ],
)
def test_pair_comparisons_on_characteristics(
    comparison: str, ordered: Any, contracted: Any, holds: bool
) -> None:
    """``between``/``in`` compare against a pair/list contracted value — the
    characteristic selector is the kind that carries one (``quantity`` is a
    typed integer)."""
    agreement = _agreement(
        agreementItem=[
            {
                "id": "ai-1",
                "productSpecification": {"id": "ps-1"},
                "productCharacteristic": [{"name": "tier", "value": contracted}],
            }
        ]
    )
    order = _order()
    order["productOrderItem"][0]["product"]["productCharacteristic"] = [
        {"name": "tier", "value": ordered}
    ]
    rules = [
        {
            "id": "cvr-tier",
            "name": "Tier within the contracted tiers",
            "ordered_value": {
                "kind": "itemCharacteristic",
                "characteristicName": "tier",
            },
            "contracted_value": {
                "kind": "agreementItemCharacteristic",
                "characteristicName": "tier",
            },
            "comparison": comparison,
        }
    ]
    if holds:
        results = validation.validate_contracted_values(
            order=order, agreement=agreement, rules=rules
        )
        assert len(results["checks"]) == 1
    else:
        with pytest.raises(TmfApiError):
            validation.validate_contracted_values(
                order=order, agreement=agreement, rules=rules
            )


def test_between_with_a_non_pair_contracted_value_is_a_violation() -> None:
    agreement = _agreement(
        agreementItem=[
            {"id": "ai-1", "productSpecification": {"id": "ps-1"}, "quantity": 5}
        ]
    )
    order = _order()
    order["productOrderItem"][0]["quantity"] = 5
    with pytest.raises(TmfApiError):
        validation.validate_contracted_values(
            order=order,
            agreement=agreement,
            rules=[_quantity_rule(comparison="between")],
        )


def test_invalid_stored_comparison_fails_closed() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        validation.validate_contracted_values(
            order=_order(),
            agreement=_agreement(),
            rules=[_quantity_rule(comparison="neq")],
        )
    assert excinfo.value.reason == "ContractedValueViolation"


def test_results_are_json_serializable() -> None:
    results = validation.validate_contracted_values(
        order=_order(), agreement=_agreement(), rules=[_quantity_rule()]
    )
    json.dumps(results)  # the results blob is stored as jsonb
