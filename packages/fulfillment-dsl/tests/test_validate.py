"""Tasks 3.2-3.4: validator phases, completeness, secret scan, references, graph, semantics."""

from __future__ import annotations

from typing import Any

import pytest
from helpers import act1, call, doc, known, retry, without

from galaxy_fulfillment_dsl.validate import ValidationIssue, validate


def codes(document: Any) -> list[str]:
    return [i.code for i in validate(document, known)]


def first(document: Any) -> ValidationIssue:
    issues = validate(document, known)
    assert issues, "expected a validation error"
    return issues[0]


def _plain(step_id: str, kind: str, **kw: Any) -> dict[str, Any]:
    return {
        **without(call(step_id), "system", "operation", "completionMode"),
        "kind": kind,
        **kw,
    }


def test_valid_documents() -> None:
    assert validate(act1(), known) == []
    assert validate(doc(call()), known) == []


# -- phase 1 -----------------------------------------------------------------------


def test_envelope_errors() -> None:
    assert codes({"dslVersion": "2.0", "steps": [call()]}) == ["UnsupportedDslVersion"]
    assert codes({"steps": [call()]}) == ["UnsupportedDslVersion"]
    assert codes(["x"]) == ["InvalidStep"]
    assert codes({"dslVersion": "1.0", "steps": []}) == ["InvalidStep"]
    assert codes({**doc(call()), "name": "n"}) == ["InvalidStep"]


def test_limits() -> None:
    many = doc(*[call(f"s{i}") for i in range(201)])
    assert codes(many) == ["LimitExceeded"]
    big = doc(call(name="x" * 190, parameters={f"k{i}": "v" * 250 for i in range(20)}))
    huge = doc(*[{**big["steps"][0], "id": f"s{i}"} for i in range(150)])
    assert codes(huge) == ["LimitExceeded"]


@pytest.mark.parametrize(
    "step",
    [
        "not-an-object",
        {**call(), "kind": "nope"},
        without(call(), "kind"),
        {**call(), "id": "Bad Id"},
        {**call(), "unexpected": 1},
        {**call(), "ponr": "yes"},
        {**call(), "completionMode": "weird"},
        {**call(), "timeout": 5},
    ],
)
def test_invalid_step_shapes(step: Any) -> None:
    assert codes(doc(step)) == ["InvalidStep"]


def test_missing_id_is_phase_one() -> None:
    assert codes(doc(without(call(), "id"))) == ["InvalidStep"]


def test_first_failing_phase_only() -> None:
    """A document violating phases 2, 3 and 5 reports only the phase-2 errors."""
    a = call("a", dependsOn=["b"], timeout="nope")
    b = call("b", dependsOn=["a"])
    dup = call("a")
    assert codes(doc(a, b, dup)) == ["DuplicateStepId"]
    assert codes(doc(a, b)) == ["InvalidDuration"]  # phase 3 beats the phase-5 cycle


def test_errors_capped_at_twenty_and_ordered_by_step() -> None:
    steps = [call(f"s{i:02d}", timeout="bad") for i in range(30)]
    issues = validate(doc(*steps), known)
    assert len(issues) == 20
    assert [i.step_id for i in issues] == [f"s{i:02d}" for i in range(20)]


# -- phase 2 ---------------------------------------------------------------------------


def test_duplicate_step_ids_named_once() -> None:
    issues = validate(doc(call("design"), call("design"), call("design")), known)
    assert [i.code for i in issues] == ["DuplicateStepId"]
    assert issues[0].step_id == "design" and "design" in issues[0].message


# -- phase 3 -----------------------------------------------------------------------------


def test_step_without_retry_policy_or_timeout() -> None:
    i = first(doc(without(call("a"), "retryPolicy")))
    assert (i.code, i.step_id, i.field) == ("MissingRetryPolicy", "a", "retryPolicy")
    i = first(doc(without(call("a"), "timeout")))
    assert (i.code, i.step_id, i.field) == ("MissingTimeout", "a", "timeout")


def test_retry_policy_rules() -> None:
    def bad(**kw: Any) -> list[str]:
        return codes(doc(call(retryPolicy=retry(**kw))))

    assert bad(maxAttempts=0) == ["InvalidRetryPolicy"]
    assert bad(maxAttempts=11) == ["InvalidRetryPolicy"]
    assert bad(backoffCoefficient=0.5) == ["InvalidRetryPolicy"]
    assert bad(backoffCoefficient=11) == ["InvalidRetryPolicy"]
    assert bad(backoffCoefficient=1.234) == ["InvalidRetryPolicy"]
    assert bad(maxInterval="PT1S", initialInterval="PT5S") == ["InvalidRetryPolicy"]
    assert bad(initialInterval="soon") == ["InvalidDuration"]
    assert bad(backoffCoefficient=1.25) == []
    partial = call(retryPolicy={"maxAttempts": 2})
    assert {i.field for i in validate(doc(partial), known)} == {
        "retryPolicy.initialInterval",
        "retryPolicy.backoffCoefficient",
        "retryPolicy.maxInterval",
    }


def test_jeopardy_interval_must_be_shorter_than_the_timeout() -> None:
    i = first(doc(call(timeout="P1D", jeopardyAfter="P1D")))
    assert (i.code, i.field) == ("JeopardyNotBeforeTimeout", "jeopardyAfter")
    assert codes(doc(call(timeout="P2D", jeopardyAfter="P1D"))) == []


@pytest.mark.parametrize(
    ("step", "code", "field"),
    [
        (without(call(), "operation"), "MissingField", "operation"),
        (without(call(), "system"), "MissingField", "system"),
        (without(call(), "completionMode"), "MissingField", "completionMode"),
        (call(completionMode="poll"), "MissingField", "pollInterval"),
        (
            call(pollInterval="x", completionMode="poll"),
            "InvalidDuration",
            "pollInterval",
        ),
        (_plain("a", "timer", duration="later"), "InvalidDuration", "duration"),
    ],
)
def test_call_and_timer_field_errors(step: Any, code: str, field: str) -> None:
    step = {**step, "id": step.get("id", "a")}
    i = first(doc(step))
    assert (i.code, i.field) == (code, field)


@pytest.mark.parametrize(
    ("kind", "missing"),
    [
        ("waitForEvent", "eventType"),
        ("fanOut", "repeats"),
        ("manualTask", "assigneeRole"),
        ("approval", "approverRole"),
        ("timer", "duration"),
        ("compensation", "compensates"),
    ],
)
def test_each_kind_requires_its_fields(kind: str, missing: str) -> None:
    i = first(doc(_plain("x", kind)))
    assert (i.code, i.step_id, i.field) == ("MissingField", "x", missing)
    assert missing in i.message


def test_each_step_kind_can_be_stored() -> None:
    steps = [
        call("c"),
        _plain("w", "waitForEvent", eventType="Done", dependsOn=["c"]),
        _plain(
            "m", "manualTask", assigneeRole="ops", taskType="review", dependsOn=["c"]
        ),
        _plain("ap", "approval", approverRole="boss", dependsOn=["c"]),
        _plain("t", "timer", duration="PT1H", dependsOn=["c"]),
        _plain("f", "fanOut", repeats=["r"], dependsOn=["c"]),
        call("r", dependsOn=[]),
        {
            **_plain(
                "u",
                "compensation",
                compensates="c",
                system="oso",
                operation="undo",
                dependsOn=["c"],
            )
        },
    ]
    assert codes(doc(*steps)) == []


def test_compensation_system_requires_operation() -> None:
    c = _plain("u", "compensation", compensates="a", system="oso", dependsOn=["a"])
    assert codes(doc(call("a"), c)) == ["MissingField"]


# -- capability target form (task 1.3, ADR-0034) ---------------------------------


def capability(step_id: str = "activate", **kw: Any) -> dict[str, Any]:
    return {
        **without(call(step_id), "system", "operation", "completionMode"),
        "capability": "activateService",
        **kw,
    }


def test_capability_target_is_accepted() -> None:
    step = capability(
        mappingId="map-activate",
        parameters={"region": "US"},
        timeout="P10D",
        jeopardyAfter="P7D",
    )
    assert validate(doc(step), known) == []


@pytest.mark.parametrize("name", ["ActivateService", "activate_service"])
def test_invalid_capability_name_is_rejected(name: str) -> None:
    issues = validate(doc(capability(capability=name)), known)
    assert len(issues) == 1
    i = issues[0]
    assert (i.code, i.step_id, i.field) == ("InvalidStep", "activate", "capability")
    assert "activate" in i.message


def test_both_target_forms_report_each_conflicting_field() -> None:
    step = call("activate", capability="activateService")
    issues = validate(doc(step), known)
    assert [i.code for i in issues] == [
        "ConflictingTarget",
        "ConflictingTarget",
        "ConflictingTarget",
    ]
    assert [i.field for i in issues] == ["system", "operation", "completionMode"]
    assert all(i.step_id == "activate" for i in issues)
    assert all("activate" in i.message and "capability" in i.message for i in issues)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("system", "oso"),
        ("operation", "doIt"),
        ("completionMode", "sync"),
        ("pollInterval", "PT30S"),
    ],
)
def test_capability_with_any_system_target_field_is_rejected(
    field: str, value: Any
) -> None:
    issues = validate(doc(capability(**{field: value})), known)
    assert [(i.code, i.step_id, i.field) for i in issues] == [
        ("ConflictingTarget", "activate", field)
    ]
    assert field in issues[0].message


def test_neither_target_form_reports_missing_target_fields() -> None:
    step = without(capability(), "capability")
    issues = validate(doc(step), known)
    assert [(i.code, i.step_id, i.field) for i in issues] == [
        ("MissingField", "activate", "system"),
        ("MissingField", "activate", "operation"),
        ("MissingField", "activate", "completionMode"),
    ]


def test_system_target_without_operation_still_names_operation() -> None:
    issues = validate(doc(without(call("activate"), "operation")), known)
    assert [(i.code, i.step_id, i.field) for i in issues] == [
        ("MissingField", "activate", "operation")
    ]


def test_capability_is_not_checked_against_known_systems() -> None:
    assert validate(doc(capability()), lambda _system: False) == []


_TARGET_FIELDS = ("capability", "system", "operation", "completionMode", "pollInterval")


@pytest.mark.parametrize("field", _TARGET_FIELDS)
def test_explicit_null_target_field_is_rejected(field: str) -> None:
    issues = validate(doc(capability(**{field: None})), known)
    assert len(issues) == 1
    i = issues[0]
    assert (i.code, i.step_id, i.field) == ("InvalidStep", "activate", field)
    assert "activate" in i.message and field in i.message and "null" in i.message


def test_explicit_null_system_target_fields_are_rejected() -> None:
    step = {
        **call("activate"),
        "system": None,
        "operation": None,
        "completionMode": None,
    }
    issues = validate(doc(step), known)
    assert [(i.code, i.step_id, i.field) for i in issues] == [
        ("InvalidStep", "activate", "system"),
        ("InvalidStep", "activate", "operation"),
        ("InvalidStep", "activate", "completionMode"),
    ]


def test_null_capability_alongside_system_target_is_rejected_as_null_not_conflict() -> (
    None
):
    step = call("activate", capability=None)
    issues = validate(doc(step), known)
    assert [(i.code, i.step_id, i.field) for i in issues] == [
        ("InvalidStep", "activate", "capability")
    ]
    assert "null" in issues[0].message
    assert "ConflictingTarget" not in [i.code for i in issues]


def test_absent_target_fields_keep_the_delivered_missing_field_rules() -> None:
    assert validate(doc(capability()), known) == []
    assert validate(doc(call("design")), known) == []
    missing = without(capability(), "capability")
    assert [(i.code, i.field) for i in validate(doc(missing), known)] == [
        ("MissingField", "system"),
        ("MissingField", "operation"),
        ("MissingField", "completionMode"),
    ]
    assert [
        (i.code, i.field) for i in validate(doc(without(call("a"), "operation")), known)
    ] == [("MissingField", "operation")]


def test_ponr_flag_is_visible_on_the_step() -> None:
    from galaxy_fulfillment_dsl.canonical import canonical_document

    canonical, _ = canonical_document(
        doc(
            call("a"), call("b", dependsOn=["a"], ponr=True), call("c", dependsOn=["b"])
        )
    )
    assert [s["ponr"] for s in canonical["steps"]] == [False, True, False]


# -- secret-shaped values (TM-SC-1) ------------------------------------------------------------------

AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
JWT = "eyJhbGciOi.eyJzdWIiOiIx.c2lnbmF0dXJl"
PEM = "-" * 5 + "BEGIN " + "RSA PRIVATE KEY" + "-" * 5
HIGH_ENTROPY = "q8Zk2Vn7Xc4Rm9TbLw3Yd6HsPj1Fg5Ae"


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"parameters": {"apiKey": "x"}}, "parameters"),
        ({"parameters": {"pwd": "x"}}, "parameters"),
        ({"parameters": {"note": AWS}}, "parameters"),
        ({"parameters": {"note": JWT}}, "parameters"),
        ({"parameters": {"note": "Bearer abc"}}, "parameters"),
        ({"parameters": {"note": PEM}}, "parameters"),
        ({"parameters": {"note": HIGH_ENTROPY}}, "parameters"),
        ({"description": "ignored"}, None),
        ({"name": HIGH_ENTROPY}, "name"),
        ({"mappingId": AWS}, "mappingId"),
    ],
)
def test_secret_shaped_values_are_rejected(
    overrides: dict[str, Any], field: str | None
) -> None:
    result = validate(doc(call(**overrides)), known)
    if field is None:  # unknown property: rejected in phase 1, not as a secret
        assert [i.code for i in result] == ["InvalidStep"]
        return
    assert [i.code for i in result] == ["SecretShapedValue"]
    assert result[0].step_id == "a" and result[0].field == field


def test_secret_error_never_echoes_the_value() -> None:
    for secret in (AWS, JWT, PEM, HIGH_ENTROPY, "Bearer topsecretvalue"):
        issues = validate(doc(call(parameters={"note": secret})), known)
        assert issues and all(secret not in i.message for i in issues)
    keyed = validate(doc(call(parameters={"password": "hunter2hunter2"})), known)
    assert keyed and "hunter2" not in keyed[0].message


@pytest.mark.parametrize(
    "value",
    [
        "123e4567-e89b-12d3-a456-426614174000",
        "P1DT2H",
        "Ship the customer a welcome kit after activation completes",
        "oso",
        "createManagedDesign",
        "a" * 40,
    ],
)
def test_secret_scan_exemptions(value: str) -> None:
    assert codes(doc(call(parameters={"note": value}))) == []


def test_secret_in_list_values_is_found() -> None:
    step = call(retryPolicy=retry(nonRetryableErrors=[HIGH_ENTROPY]))
    assert codes(doc(step)) == ["SecretShapedValue"]


def test_secret_scan_covers_capability_and_parameters() -> None:
    issues = validate(doc(capability(capability=HIGH_ENTROPY)), known)
    assert [i.code for i in issues] == ["SecretShapedValue"]
    assert (issues[0].step_id, issues[0].field) == ("activate", "capability")
    assert HIGH_ENTROPY not in issues[0].message
    parameters = validate(doc(capability(parameters={"note": HIGH_ENTROPY})), known)
    assert [i.code for i in parameters] == ["SecretShapedValue"]
    assert (parameters[0].step_id, parameters[0].field) == ("activate", "parameters")


# -- phase 4 -----------------------------------------------------------------------------------------


def test_references() -> None:
    i = first(doc(call("a", system="ghost")))
    assert (i.code, i.step_id) == ("UnknownSystem", "a") and "ghost" in i.message
    i = first(doc(call("notify", dependsOn=["ghost"])))
    assert (
        i.code == "UnknownDependency" and "notify" in i.message and "ghost" in i.message
    )
    assert codes(doc(_plain("f", "fanOut", repeats=["ghost"]))) == ["UnknownStep"]
    c = _plain("u", "compensation", compensates="ghost", dependsOn=[])
    assert codes(doc(c)) == ["UnknownStep"]
    comp_sys = _plain(
        "u",
        "compensation",
        compensates="a",
        system="ghost",
        operation="x",
        dependsOn=["a"],
    )
    assert codes(doc(call("a"), comp_sys)) == ["UnknownSystem"]


# -- phase 5 --------------------------------------------------------------------------------------------


def test_cycles_are_named() -> None:
    i = first(doc(call("b", dependsOn=["a"]), call("a", dependsOn=["b"])))
    assert i.code == "CyclicDependency" and "a -> b -> a" in i.message
    three = doc(
        call("c", dependsOn=["b"]),
        call("b", dependsOn=["a"]),
        call("a", dependsOn=["c"]),
    )
    assert "a -> c -> b -> a" in first(three).message
    assert "a -> a" in first(doc(call("a", dependsOn=["a"]))).message


def test_cycle_through_fan_out_implications() -> None:
    steps = [
        call("m1", dependsOn=[]),
        _plain("f", "fanOut", repeats=["m1"], dependsOn=["after"]),
        call("after", dependsOn=["f"]),
    ]
    assert codes(doc(*steps)) == ["CyclicDependency"]


# -- phase 6 -----------------------------------------------------------------------------------------------


def comp(step_id: str, target: str, **kw: Any) -> dict[str, Any]:
    return _plain(
        step_id,
        "compensation",
        compensates=target,
        system="oso",
        operation="undo",
        dependsOn=[target],
        **kw,
    )


def test_compensation_for_a_call_step_is_stored() -> None:
    assert codes(doc(call("design"), comp("cancel-design", "design"))) == []


def test_compensation_on_ponr_is_rejected() -> None:
    i = first(doc(call("go", ponr=True), comp("undo-go", "go")))
    assert (
        i.code == "CompensationOnPonr"
        and "PONR steps cannot be compensated" in i.message
    )
    chain = doc(
        call("p", ponr=True), call("after", dependsOn=["p"]), comp("undo", "after")
    )
    assert codes(chain) == ["CompensationOnPonr"]  # a step depending on a PONR step
    assert codes(doc(call("a"), comp("u", "a", ponr=True))) == ["CompensationOnPonr"]


def test_compensation_target_rules() -> None:
    other = call("later", dependsOn=[])
    c = _plain(
        "u",
        "compensation",
        compensates="later",
        system="oso",
        operation="x",
        dependsOn=[],
    )
    assert codes(doc(other, c)) == ["CompensationTargetNotAncestor"]
    fan = doc(call("m"), _plain("f", "fanOut", repeats=["m"]), comp("u", "f"))
    assert "CompensationTargetNotAncestor" in codes(fan)
    two = doc(call("a"), comp("u1", "a"), comp("u2", "a"))
    assert codes(two) == ["DuplicateCompensation"]
    on_comp = doc(
        call("a"),
        comp("u1", "a"),
        _plain("u2", "compensation", compensates="u1", dependsOn=["u1"]),
    )
    assert "CompensationTargetNotAncestor" in codes(on_comp)


def test_no_step_may_depend_on_a_compensation() -> None:
    steps = doc(call("a"), comp("u", "a"), call("b", dependsOn=["u"]))
    assert codes(steps) == ["DependsOnCompensation"]


def test_fan_out_rules() -> None:
    def fan(members: list[str], **kw: Any) -> dict[str, Any]:
        return _plain("f", "fanOut", repeats=members, **kw)

    ok = doc(call("m"), fan(["m"]))
    assert codes(ok) == []
    nested = doc(call("m"), fan(["g"]), _plain("g", "fanOut", repeats=["m"]))
    assert "InvalidFanOut" in codes(nested)
    two_groups = doc(call("m"), fan(["m"]), _plain("f2", "fanOut", repeats=["m"]))
    assert codes(two_groups) == ["InvalidFanOut"]
    own = doc(call("m", dependsOn=["f"]), fan(["m"]))
    assert "InvalidFanOut" in codes(own) or "CyclicDependency" in codes(own)
    member_dep = doc(call("m"), fan(["m"], dependsOn=["m"]))
    assert "InvalidFanOut" in codes(member_dep) or "CyclicDependency" in codes(
        member_dep
    )
    cross = doc(
        call("m1"),
        call("m2", dependsOn=["m1"]),
        fan(["m1"]),
        _plain("f2", "fanOut", repeats=["m2"]),
    )
    assert codes(cross) == ["InvalidFanOut"]
    straddle = doc(call("a"), call("m"), fan(["m"]), comp("u", "m"))
    assert codes(straddle) == ["InvalidFanOut"]


def test_compensation_inside_a_fan_out_group_is_valid() -> None:
    assert validate(act1(), known) == []
