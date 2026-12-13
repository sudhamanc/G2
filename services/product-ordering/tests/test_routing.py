"""Unit tests for the pure routing predicate library (task 2.1).

Covers the operator/field predicate matrix, the implicit-AND semantics,
first-match-wins and reorder precedence (D9), the default path, and the
purity guarantee (no ``eval``/``exec``/expression-engine import — the
threat-model build-verification point 2).
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path
from typing import Any

import pytest

from product_ordering import routing


def _rule(
    rule_id: str,
    name: str,
    condition: list[dict[str, Any]],
    target_path: str = "agreement",
) -> routing.RoutingRule:
    return routing.RoutingRule(
        id=rule_id, name=name, condition=tuple(condition), target_path=target_path
    )


def _pred(field: str, op: str, value: Any) -> dict[str, Any]:
    return {"field": field, "op": op, "value": value}


def _order(**overrides: Any) -> dict[str, Any]:
    order: dict[str, Any] = {
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "productSpecification": {"id": "ps-1", "version": "1"},
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "value": 100},
                        {"name": "customProduct", "value": True},
                    ],
                },
            }
        ],
        "place": [{"code": "site-a"}, {"code": "site-b"}, {"code": "site-c"}],
        "requestedStartDate": "2027-01-15T00:00:00Z",
        "requestedCompletionDate": "2027-06-30T00:00:00Z",
    }
    order.update(overrides)
    return order


# --------------------------------------------------------------------------
# The operator/field predicate matrix
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "op", "value", "expected"),
    [
        # productSpecification.id — string field, eq/in only.
        ("productSpecification.id", "eq", "ps-1", True),
        ("productSpecification.id", "eq", "ps-2", False),
        ("productSpecification.id", "in", ["ps-1", "ps-9"], True),
        ("productSpecification.id", "in", ["ps-9"], False),
        # itemCharacteristic.<name> — any carried value.
        ("itemCharacteristic.customProduct", "eq", True, True),
        ("itemCharacteristic.customProduct", "eq", False, False),
        ("itemCharacteristic.bandwidthMbps", "eq", 100, True),
        ("itemCharacteristic.bandwidthMbps", "eq", 101, False),
        ("itemCharacteristic.bandwidthMbps", "gt", 50, True),
        ("itemCharacteristic.bandwidthMbps", "gte", 100, True),
        ("itemCharacteristic.bandwidthMbps", "lt", 100, False),
        ("itemCharacteristic.bandwidthMbps", "lte", 100, True),
        ("itemCharacteristic.customProduct", "in", [True], True),
        ("itemCharacteristic.sowType", "eq", "custom", False),  # not carried
        # siteCount — integer comparisons.
        ("siteCount", "gt", 2, True),
        ("siteCount", "gt", 3, False),
        ("siteCount", "gte", 3, True),
        ("siteCount", "lt", 4, True),
        ("siteCount", "lte", 3, True),
        ("siteCount", "eq", 3, True),
        ("siteCount", "eq", 4, False),
        ("siteCount", "in", [3, 4], True),
        ("siteCount", "between", [2, 3], True),
        ("siteCount", "between", [4, 5], False),
        # requested dates — date-time comparisons.
        ("requestedStartDate", "eq", "2027-01-15T00:00:00Z", True),
        ("requestedStartDate", "lt", "2027-02-01T00:00:00Z", True),
        ("requestedStartDate", "gt", "2027-02-01T00:00:00Z", False),
        ("requestedCompletionDate", "lte", "2027-06-30T00:00:00Z", True),
        ("requestedCompletionDate", "gte", "2027-07-01T00:00:00Z", False),
        (
            "requestedCompletionDate",
            "between",
            [
                "2027-01-01T00:00:00Z",
                "2027-06-30T00:00:00Z",
            ],
            True,
        ),
    ],
)
def test_predicate_matrix(field: str, op: str, value: Any, expected: bool) -> None:
    rule = _rule("r-1", "rule", [_pred(field, op, value)])
    decision = routing.evaluate([rule], _order())
    assert (decision.fired_rule is not None) is expected


def test_eq_is_type_aware_bool_never_equals_number() -> None:
    """``True`` must not equal ``1`` (Python's bool/int identity)."""
    order = _order()
    order["productOrderItem"][0]["product"]["productCharacteristic"] = [
        {"name": "flag", "value": True}
    ]
    rule = _rule("r-1", "rule", [_pred("itemCharacteristic.flag", "eq", 1)])
    assert routing.evaluate([rule], order).fired_rule is None


def test_multi_valued_field_matches_any_occurrence() -> None:
    order = _order()
    order["productOrderItem"].append(
        {
            "id": "2",
            "action": "add",
            "product": {
                "productSpecification": {"id": "ps-2"},
                "productCharacteristic": [
                    {"name": "customProduct", "value": True},
                ],
            },
        }
    )
    rule = _rule("r-1", "rule", [_pred("productSpecification.id", "eq", "ps-2")])
    assert routing.evaluate([rule], order).fired_rule is not None


# --------------------------------------------------------------------------
# RC-IA-3: mixed datetime awareness is incomparable (fail closed), for every
# operator — an offset-aware vs offset-naive pair must NOT raise TypeError
# (which would surface as a 500 on the intake path); the predicate simply
# does not match.
# --------------------------------------------------------------------------

_AWARE_ORDER_DATE = "2027-06-15T00:00:00Z"
_NAIVE_ORDER_DATE = "2027-06-15T00:00:00"

#: op → (a rule value that makes the predicate match an aware order date,
#: the same value in naive form).
_MATCHING_RULE_VALUES: dict[str, tuple[Any, Any]] = {
    "eq": ("2027-06-15T00:00:00Z", "2027-06-15T00:00:00"),
    "in": (["2027-06-15T00:00:00Z"], ["2027-06-15T00:00:00"]),
    "between": (
        ["2027-06-01T00:00:00Z", "2027-06-30T00:00:00Z"],
        ["2027-06-01T00:00:00", "2027-06-30T00:00:00"],
    ),
    "gt": ("2027-06-10T00:00:00Z", "2027-06-10T00:00:00"),
    "gte": ("2027-06-10T00:00:00Z", "2027-06-10T00:00:00"),
    "lt": ("2027-06-30T00:00:00Z", "2027-06-30T00:00:00"),
    "lte": ("2027-06-30T00:00:00Z", "2027-06-30T00:00:00"),
}


@pytest.mark.parametrize("op", sorted(_MATCHING_RULE_VALUES))
def test_mixed_awareness_dates_are_incomparable_for_every_operator(op: str) -> None:
    aware_value, naive_value = _MATCHING_RULE_VALUES[op]
    aware_rule = _rule(
        "r-1", "rule", [_pred("requestedCompletionDate", op, aware_value)]
    )
    naive_rule = _rule(
        "r-1", "rule", [_pred("requestedCompletionDate", op, naive_value)]
    )

    # Same awareness → the comparison holds → the rule fires.
    fired = routing.evaluate(
        [aware_rule], _order(requestedCompletionDate=_AWARE_ORDER_DATE)
    )
    assert fired.fired_rule is not None
    fired = routing.evaluate(
        [naive_rule], _order(requestedCompletionDate=_NAIVE_ORDER_DATE)
    )
    assert fired.fired_rule is not None

    # Mixed awareness → incomparable → the rule does NOT fire (fail closed),
    # and — the RC-IA-3 repro — nothing raises.
    assert (
        routing.evaluate(
            [aware_rule], _order(requestedCompletionDate=_NAIVE_ORDER_DATE)
        ).fired_rule
        is None
    )
    assert (
        routing.evaluate(
            [naive_rule], _order(requestedCompletionDate=_AWARE_ORDER_DATE)
        ).fired_rule
        is None
    )


def test_mixed_awareness_repro_does_not_raise() -> None:
    """The exact RC-IA-3 repro: an aware rule value against a naive order date
    returned an uncaught TypeError; it must now be a clean no-match."""
    rule = _rule(
        "r-1", "rule", [_pred("requestedCompletionDate", "lte", _AWARE_ORDER_DATE)]
    )
    decision = routing.evaluate(
        [rule], _order(requestedCompletionDate=_NAIVE_ORDER_DATE)
    )
    assert decision.fired_rule is None
    assert decision.required_path == "transactional"


# --------------------------------------------------------------------------
# Implicit AND within a rule
# --------------------------------------------------------------------------


def test_all_predicates_must_match_implicit_and() -> None:
    rule = _rule(
        "r-1",
        "rule",
        [
            _pred("itemCharacteristic.customProduct", "eq", True),
            _pred("siteCount", "gt", 10),
        ],
    )
    # customProduct matches, siteCount (3) does not → the rule does not fire.
    assert routing.evaluate([rule], _order()).fired_rule is None
    big = _order(place=[{"code": f"s-{i}"} for i in range(12)])
    assert routing.evaluate([rule], big).fired_rule is not None


# --------------------------------------------------------------------------
# First-match-wins and reorder precedence (D9)
# --------------------------------------------------------------------------


def test_first_match_wins() -> None:
    first = _rule("r-1", "first", [_pred("siteCount", "gt", 2)], "transactional")
    second = _rule("r-2", "second", [_pred("siteCount", "gt", 2)], "agreement")
    decision = routing.evaluate([first, second], _order())
    assert decision.required_path == "transactional"
    assert decision.fired_rule is not None and decision.fired_rule.id == "r-1"


def test_reorder_changes_precedence_without_content_change() -> None:
    """A transactional override stored before the agreement rules acts as an
    override; reordering changes which rule fires (D9)."""
    override = _rule(
        "r-override",
        "priority orders stay transactional",
        [_pred("itemCharacteristic.priorityOrder", "eq", True)],
        "transactional",
    )
    site_count = _rule(
        "r-site", "site count", [_pred("siteCount", "gt", 10)], "agreement"
    )
    order = _order(place=[{"code": f"s-{i}"} for i in range(12)])
    order["productOrderItem"][0]["product"]["productCharacteristic"].append(
        {"name": "priorityOrder", "value": True}
    )
    # Override first → transactional.
    decision = routing.evaluate([override, site_count], order)
    assert decision.required_path == "transactional"
    assert decision.fired_rule is not None and decision.fired_rule.id == "r-override"
    # Site-count rule first → agreement.
    decision = routing.evaluate([site_count, override], order)
    assert decision.required_path == "agreement"
    assert decision.fired_rule is not None and decision.fired_rule.id == "r-site"


def test_default_path_when_no_rule_matches() -> None:
    rule = _rule("r-1", "rule", [_pred("siteCount", "gt", 10)])
    decision = routing.evaluate([rule], _order())
    assert decision.required_path == "transactional"
    assert decision.fired_rule is None


def test_empty_rule_set_defaults_to_transactional() -> None:
    decision = routing.evaluate([], _order())
    assert decision.required_path == "transactional"
    assert decision.fired_rule is None


def test_decision_carries_the_fired_rule_id_and_name() -> None:
    rule = _rule(
        "r-site",
        "More than ten sites requires the agreement path",
        [_pred("siteCount", "gt", 10)],
    )
    order = _order(place=[{"code": f"s-{i}"} for i in range(12)])
    decision = routing.evaluate([rule], order)
    assert decision.fired_rule is not None
    assert decision.fired_rule.id == "r-site"
    assert decision.fired_rule.name == "More than ten sites requires the agreement path"


# --------------------------------------------------------------------------
# Purity (threat-model build-verification point 2)
# --------------------------------------------------------------------------


def test_module_has_no_eval_exec_or_expression_engine() -> None:
    """The grep the task's verify line names: no ``eval``/``exec`` and no
    expression-engine import anywhere in the module."""
    source = Path(inspect.getfile(routing)).read_text(encoding="utf-8")
    code = "\n".join(
        line for line in source.splitlines() if not line.strip().startswith("#")
    )
    assert not re.search(r"\beval\s*\(", code), "eval() in routing.py"
    assert not re.search(r"\bexec\s*\(", code), "exec() in routing.py"
    for engine in ("jsonata", "cel", "simpleeval", "asteval", "dpath", "jmespath"):
        assert engine not in code.lower(), f"expression engine {engine!r} in routing.py"
    # No I/O or nondeterminism: no imports beyond stdlib typing/dataclasses.
    imports = re.findall(r"^(?:from|import)\s+([\w.]+)", source, re.MULTILINE)
    allowed = {
        "collections.abc",
        "dataclasses",
        "datetime",
        "typing",
        "product_ordering",
        "__future__",
    }
    for module in imports:
        assert module.split(".")[0] in {a.split(".")[0] for a in allowed}, module


# --------------------------------------------------------------------------
# Save-time vocabulary validation (the pure half; the API 400s are in
# test_intake_rules.py)
# --------------------------------------------------------------------------


def test_validate_condition_accepts_the_default_rule_set() -> None:
    routing.validate_condition([_pred("itemCharacteristic.customProduct", "eq", True)])
    routing.validate_condition([_pred("itemCharacteristic.sowType", "eq", "custom")])
    routing.validate_condition(
        [
            _pred(
                "itemCharacteristic.siteDatesMode",
                "in",
                ["staggered", "customer-driven"],
            )
        ]
    )
    routing.validate_condition([_pred("siteCount", "gt", 10)])
    routing.validate_condition(
        [_pred("requestedCompletionDate", "lte", "2027-06-30T00:00:00Z")]
    )


@pytest.mark.parametrize(
    ("condition", "named"),
    [
        ([_pred("unknownField", "eq", 1)], "unknownField"),
        ([_pred("siteCount", "neq", 1)], "neq"),
        ([_pred("siteCount", "gt", "ten")], "siteCount"),
        ([_pred("productSpecification.id", "gt", "ps-1")], "productSpecification.id"),
        ([_pred("siteCount", "in", 3)], "siteCount"),
        ([_pred("siteCount", "between", [1, 2, 3])], "siteCount"),
        ([_pred("productSpecification.id", "between", ["a", "b"])], "between"),
        ([_pred("itemCharacteristic.x", "eq", {"nested": 1})], "itemCharacteristic.x"),
        ([{"field": "siteCount", "op": "gt"}], "condition[0]"),
        ([_pred("siteCount", "gt", 10), {"bad": True}], "condition[1]"),
        ([], "condition"),
        ("not-a-list", "condition"),
    ],
)
def test_validate_condition_rejects_naming_the_offender(
    condition: Any, named: str
) -> None:
    with pytest.raises(routing.InvalidConditionError) as excinfo:
        routing.validate_condition(condition)
    assert named in str(excinfo.value)


def test_validate_condition_returns_parsed_predicates() -> None:
    parsed = routing.validate_condition([_pred("siteCount", "gt", 10)])
    assert parsed == ({"field": "siteCount", "op": "gt", "value": 10},)
