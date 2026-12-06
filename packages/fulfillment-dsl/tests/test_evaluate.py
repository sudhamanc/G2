"""Task 3.6: conditions and the deterministic decomposition evaluator (ADR-0007)."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from galaxy_fulfillment_dsl.conditions import (
    InvalidConditionError,
    load_condition,
    parse_condition,
)
from galaxy_fulfillment_dsl.evaluate import (
    EvaluationInput,
    InvalidEvaluationInputError,
    InvalidMappingError,
    Rule,
    RuleTarget,
    check_mappings,
    evaluate,
    validate_evaluation_input,
)

DECLARED = {
    "bandwidthMbps": "integer",
    "tier": "string",
    "ratio": "decimal",
    "managed": "boolean",
}


def pred(name: str, op: str, value: Any) -> dict[str, Any]:
    return {"characteristic": name, "op": op, "value": value}


def rule(condition: list[dict[str, Any]], *targets: RuleTarget) -> Rule:
    return Rule("rule-1", 3, load_condition(condition), targets)


CFS = RuleTarget("cfs-id", "CFS", "perSite", (("bandwidthMbps", "bandwidth"),))
RFS = RuleTarget("rfs-id", "RFS", "perItem")


def item(
    chars: dict[str, Any] | None = None, sites: tuple[str, ...] = ()
) -> EvaluationInput:
    return EvaluationInput(chars or {}, sites)


# -- golden table: eq / in / between -----------------------------------------------------------


@pytest.mark.parametrize(
    ("predicate", "chars", "expected"),
    [
        (pred("tier", "eq", "gold"), {"tier": "gold"}, True),
        (pred("tier", "eq", "gold"), {"tier": "silver"}, False),
        (pred("bandwidthMbps", "eq", 500), {"bandwidthMbps": 500}, True),
        (
            pred("bandwidthMbps", "eq", 500),
            {"bandwidthMbps": "500"},
            False,
        ),  # no coercion
        (pred("tier", "eq", "500"), {"tier": 500}, False),
        (pred("managed", "eq", True), {"managed": True}, True),
        (
            pred("managed", "eq", True),
            {"managed": 1},
            False,
        ),  # booleans are not numbers
        (pred("bandwidthMbps", "eq", 1), {"bandwidthMbps": True}, False),
        (pred("ratio", "eq", 1.5), {"ratio": 1.5}, True),
        (pred("ratio", "eq", 1), {"ratio": 1.0}, True),
        (pred("tier", "in", ["gold", "silver"]), {"tier": "silver"}, True),
        (pred("tier", "in", ["gold", "silver"]), {"tier": "bronze"}, False),
        (pred("bandwidthMbps", "in", [100, 500]), {"bandwidthMbps": 500}, True),
        (
            pred("bandwidthMbps", "between", {"min": 100, "max": 500}),
            {"bandwidthMbps": 100},
            True,
        ),
        (
            pred("bandwidthMbps", "between", {"min": 100, "max": 500}),
            {"bandwidthMbps": 500},
            True,
        ),
        (
            pred("bandwidthMbps", "between", {"min": 100, "max": 500}),
            {"bandwidthMbps": 99},
            False,
        ),
        (
            pred("bandwidthMbps", "between", {"min": 100, "max": 500}),
            {"bandwidthMbps": 501},
            False,
        ),
        (
            pred("bandwidthMbps", "between", {"min": 100, "max": 500}),
            {"bandwidthMbps": "200"},
            False,
        ),
        (pred("ratio", "between", {"min": 0.1, "max": 0.3}), {"ratio": 0.3}, True),
        (pred("bandwidthMbps", "eq", 5), {}, False),  # absent characteristic -> false
        (pred("bandwidthMbps", "between", {"min": 1, "max": 9}), {"tier": "x"}, False),
    ],
)
def test_predicate_table(
    predicate: dict[str, Any], chars: dict[str, Any], expected: bool
) -> None:
    result = evaluate(rule([predicate], RFS), item(chars))
    assert (result.outcome == "MATCHED") is expected


def test_absent_condition_always_matches() -> None:
    assert evaluate(rule([], RFS), item()).outcome == "MATCHED"
    assert load_condition(None) == ()


def test_conditions_are_anded() -> None:
    cond = [
        pred("tier", "eq", "gold"),
        pred("bandwidthMbps", "between", {"min": 100, "max": 500}),
    ]
    assert (
        evaluate(rule(cond, RFS), item({"tier": "gold", "bandwidthMbps": 200})).outcome
        == "MATCHED"
    )
    assert (
        evaluate(rule(cond, RFS), item({"tier": "gold", "bandwidthMbps": 900})).outcome
        == "NO_APPLICABLE_RULE"
    )


# -- outcomes, ordering, per-site expansion, mappings -----------------------------------------------


def test_outcomes() -> None:
    assert evaluate(None, item()).outcome == "NO_ACTIVE_RULE"
    no_match = evaluate(rule([pred("tier", "eq", "gold")], RFS), item({"tier": "x"}))
    assert (no_match.outcome, no_match.results, no_match.rule_version_number) == (
        "NO_APPLICABLE_RULE",
        (),
        3,
    )
    matched = evaluate(rule([], RFS), item())
    assert (matched.rule_id, matched.rule_version_number) == ("rule-1", 3)


def test_evaluation_selects_the_matching_condition_and_stamps_version() -> None:
    result = evaluate(
        rule([pred("bandwidthMbps", "eq", 500)], CFS, RFS),
        item({"bandwidthMbps": 500}, ("A",)),
    )
    assert result.outcome == "MATCHED"
    assert [r.spec_id for r in result.results] == ["cfs-id", "rfs-id"]  # declared order


def test_per_site_target_expands_per_site_in_sample_order() -> None:
    result = evaluate(
        rule([], CFS, RFS), item({"bandwidthMbps": 100}, ("site-C", "site-A", "site-B"))
    )
    assert [(r.spec_id, r.site_id) for r in result.results] == [
        ("cfs-id", "site-C"),
        ("cfs-id", "site-A"),
        ("cfs-id", "site-B"),
        ("rfs-id", None),
    ]
    assert (
        evaluate(rule([], CFS), item()).results == ()
    )  # no sites -> zero per-site results


def test_characteristic_mapping_and_absent_source_omitted() -> None:
    result = evaluate(rule([], CFS), item({"bandwidthMbps": 250}, ("A",)))
    assert result.results[0].characteristics == {"bandwidth": 250}
    assert result.results[0].to_dict()["siteId"] == "A"
    absent = evaluate(rule([], CFS), item({}, ("A",)))
    assert absent.results[0].characteristics == {}


def test_mapping_to_undeclared_characteristic_is_rejected() -> None:
    check_mappings([("bandwidthMbps", "bandwidth")], DECLARED, {"bandwidth"})
    with pytest.raises(InvalidMappingError, match="nope"):
        check_mappings([("bandwidthMbps", "nope")], DECLARED, {"bandwidth"})
    with pytest.raises(InvalidMappingError, match="ghost"):
        check_mappings([("ghost", "bandwidth")], DECLARED, {"bandwidth"})


# -- determinism -------------------------------------------------------------------------------------------


@given(
    st.dictionaries(
        st.sampled_from(sorted(DECLARED)),
        st.one_of(st.integers(-5, 1000), st.text(max_size=8), st.booleans()),
    ),
    st.lists(st.sampled_from(["A", "B", "C"]), unique=True, max_size=3),
)
def test_same_input_decomposes_identically(
    chars: dict[str, Any], sites: list[str]
) -> None:
    r = rule([pred("bandwidthMbps", "between", {"min": 10, "max": 1000})], CFS, RFS)
    inp = item(chars, tuple(sites))
    assert evaluate(r, inp) == evaluate(r, inp)


# -- save-time condition validation -----------------------------------------------------------------------


def test_undeclared_characteristic_is_rejected_and_named() -> None:
    with pytest.raises(InvalidConditionError, match="colour") as ei:
        parse_condition([pred("colour", "eq", "red")], DECLARED)
    assert ei.value.characteristic == "colour"


@pytest.mark.parametrize(
    "bad",
    [
        pred("tier", "eq", 5),
        pred("bandwidthMbps", "eq", "5"),
        pred("bandwidthMbps", "eq", 1.5),  # integer accepts JSON integers only
        pred("managed", "eq", "true"),
        pred("tier", "in", []),
        pred("tier", "in", ["a", 1]),
        pred("tier", "in", ["x"] * 51),
        pred("tier", "in", "gold"),
        pred("managed", "in", [True]),
        pred("tier", "between", {"min": 1, "max": 2}),
        pred("managed", "between", {"min": 1, "max": 2}),
        pred("bandwidthMbps", "between", {"min": 5, "max": 1}),
        pred("bandwidthMbps", "between", {"min": 1}),
        pred("bandwidthMbps", "between", {"min": 1, "max": "9"}),
        pred("bandwidthMbps", "between", {"min": 1, "max": 9, "x": 1}),
        pred("bandwidthMbps", "gt", 1),
        {"characteristic": "tier", "op": "eq"},
        {"characteristic": "tier", "op": "eq", "value": "a", "extra": 1},
        "not-a-predicate",
    ],
)
def test_invalid_predicates(bad: Any) -> None:
    with pytest.raises(InvalidConditionError):
        parse_condition([bad], DECLARED)


def test_condition_level_limits() -> None:
    with pytest.raises(InvalidConditionError):
        parse_condition(
            [pred("tier", "eq", "a"), pred("tier", "eq", "b")], DECLARED
        )  # one per characteristic
    many = {f"c{i}": "string" for i in range(21)}
    with pytest.raises(InvalidConditionError):
        parse_condition([pred(n, "eq", "x") for n in many], many)
    with pytest.raises(InvalidConditionError):
        parse_condition({"not": "a list"}, DECLARED)
    ok = parse_condition([pred("ratio", "eq", 2), pred("tier", "in", ["a"])], DECLARED)
    assert [p.to_dict()["op"] for p in ok] == ["eq", "in"]
    assert parse_condition(
        [pred("bandwidthMbps", "between", {"min": 1, "max": 2})], DECLARED
    )[0].to_dict()["value"] == {"min": 1, "max": 2}


# -- input bounds (TM-SC-2) ------------------------------------------------------------------------------------


def test_input_bounds() -> None:
    assert validate_evaluation_input(
        {"a": 1, "b": "x", "c": True}, ["s1", "s2"]
    ).sites == ("s1", "s2")
    assert validate_evaluation_input(None, None) == EvaluationInput({}, ())
    bad: list[tuple[Any, Any]] = [
        ({f"c{i}": 1 for i in range(101)}, []),
        ({"1bad": 1}, []),
        ({"a" * 65: 1}, []),
        ({"a": "x" * 257}, []),
        ({"a": [1]}, []),
        ({"a": float("nan")}, []),
        ({}, [f"s{i}" for i in range(101)]),
        ({}, ["a", "a"]),
        ({}, ["bad id"]),
        ({}, [[]]),  # non-string site id must not reach set() (m-0140)
        ({}, [5]),
        ({}, "sites"),
        ("chars", []),
    ]
    for chars, sites in bad:
        with pytest.raises(InvalidEvaluationInputError):
            validate_evaluation_input(chars, sites)
    assert validate_evaluation_input({"a": "x" * 256}, [f"s{i}" for i in range(100)])
