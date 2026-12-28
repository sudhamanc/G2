"""Unit tests for ``service_catalog.registry_validation`` (task 5.3).

Pure, no-I/O validation: archetype candidate rules 4a-4g, product-specification
declaration rules 1-4 (exact message strings from product-catalog task 4.3),
candidate-vs-active-declaration guards (F-3 modifier domain edits included) and
the registry status transition rules (same-status no-op, retired -> active 409).
"""

from __future__ import annotations

from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from service_catalog.product_catalog_client import (
    ModifierDeclarationView,
    ProductSpecView,
)
from service_catalog.registry_validation import (
    declaration_problem,
    evaluate_status_change,
    ponr_step,
    ponr_step_name,
    validate_active_declarations,
    validate_archetype_candidate,
    validate_archetype_candidate_declarations,
    validate_declaration,
    validate_modifier_allowed_values_edit,
    validate_modifier_candidate_declarations,
    validate_modifier_retirement,
    validate_pattern_published,
)

BASE_PATTERN_ID = "33333333-3333-3333-3333-333333333333"
VARIANT_PATTERN_ID = "44444444-4444-4444-4444-444444444444"
OTHER_PATTERN_ID = "55555555-5555-5555-5555-555555555555"
OTHER_ARCHETYPE_ID = "66666666-6666-6666-6666-666666666666"

# -- fixtures -----------------------------------------------------------------------


def step(
    step_id: str, *, name: str | None = None, ponr: bool = False
) -> dict[str, Any]:
    out: dict[str, Any] = {"id": step_id, "kind": "callSystem", "ponr": ponr}
    if name is not None:
        out["name"] = name
    return out


def pattern(
    pattern_id: str,
    *,
    status: str = "published",
    steps: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": pattern_id,
        "lifecycle_status": status,
        "content": {
            "dslVersion": "1.0",
            "steps": (
                steps
                if steps is not None
                else [step("activate", name="Service activated", ponr=True)]
            ),
        },
    }


def enumerated(
    code: str = "install",
    *,
    allowed: tuple[str, ...] = ("self", "pro", "takeover", "none"),
    status: str = "active",
) -> dict[str, Any]:
    return {
        "code": code,
        "status": status,
        "value_type": "enumerated",
        "allowed_values": list(allowed),
        "minimum": None,
        "maximum": None,
    }


def integer(
    code: str = "quantitySeat",
    *,
    minimum: int | None = 1,
    maximum: int | None = 10000,
    status: str = "active",
) -> dict[str, Any]:
    return {
        "code": code,
        "status": status,
        "value_type": "integer",
        "allowed_values": [],
        "minimum": minimum,
        "maximum": maximum,
    }


def pattern_map() -> dict[str, dict[str, Any] | None]:
    return {
        BASE_PATTERN_ID: pattern(
            BASE_PATTERN_ID,
            steps=[
                step("design", ponr=False),
                step("activate", name="Service activated", ponr=True),
            ],
        ),
        VARIANT_PATTERN_ID: pattern(
            VARIANT_PATTERN_ID,
            steps=[
                step("prepare", ponr=False),
                step("construct", name="Construction complete", ponr=True),
            ],
        ),
        OTHER_PATTERN_ID: pattern(
            OTHER_PATTERN_ID,
            steps=[step("handoff", name="Handoff complete", ponr=True)],
        ),
    }


def modifier_map() -> dict[str, dict[str, Any] | None]:
    return {
        "install": enumerated("install"),
        "billingModel": enumerated(
            "billingModel",
            allowed=(
                "flatRecurring",
                "tiered",
                "perSeat",
                "usage",
                "oneTime",
                "milestone",
            ),
        ),
        "buildRequired": enumerated("buildRequired", allowed=("yes", "no")),
        "delivery": enumerated(
            "delivery", allowed=("onNet", "offNet", "partner", "external")
        ),
        "highAvailability": enumerated("highAvailability", allowed=("yes", "no")),
        "quantitySeat": integer("quantitySeat"),
    }


def variant(
    pattern_id: str = BASE_PATTERN_ID,
    *,
    condition: tuple[dict[str, Any], ...] = ({"modifier": "install", "value": "pro"},),
    override: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "pattern_id": pattern_id,
        "condition": [dict(pair) for pair in condition],
    }
    if override is not None:
        out["ponr_milestone_override"] = override
    return out


def candidate(
    *,
    code: str = "ship-and-bill",
    status: str = "active",
    pattern_id: str = BASE_PATTERN_ID,
    ponr_milestone: str = "Service activated",
    applicable_modifiers: tuple[str, ...] = ("install",),
    variants: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    return {
        "code": code,
        "status": status,
        "pattern_id": pattern_id,
        "ponr_milestone": ponr_milestone,
        "applicable_modifiers": list(applicable_modifiers),
        "variants": [dict(item) for item in variants],
    }


def error_of(call: Any) -> TmfApiError:
    with pytest.raises(TmfApiError) as exc_info:
        call()
    return exc_info.value


def assert_invalid(err: TmfApiError) -> None:
    assert err.kind is TmfErrorKind.VALIDATION
    assert err.reason == "InvalidInput"


# -- pattern / PONR rules 4a-4b -----------------------------------------------------


def test_published_patterns__unknown_pattern_is_rejected_naming_pattern() -> None:
    err = error_of(lambda: validate_pattern_published(None, "fp-unknown"))
    assert_invalid(err)
    assert err.message == "Fulfillment pattern 'fp-unknown' does not exist"


@pytest.mark.parametrize("status", ["draft", "test", "retired"])
def test_published_patterns__unpublished_pattern_is_rejected_naming_pattern_and_state(
    status: str,
) -> None:
    err = error_of(
        lambda: validate_pattern_published(pattern("fp-1", status=status), "fp-1")
    )
    assert_invalid(err)
    assert err.message == f"Fulfillment pattern 'fp-1' is in state '{status}'"


def test_published_patterns__published_pattern_is_accepted() -> None:
    published = pattern("fp-1")
    assert validate_pattern_published(published, "fp-1") is published


def test_archetype_validation__draft_base_pattern_is_rejected_naming_pattern_and_state() -> (
    None
):
    patterns = pattern_map()
    patterns[BASE_PATTERN_ID] = pattern(
        BASE_PATTERN_ID,
        status="draft",
        steps=[step("activate", name="Service activated", ponr=True)],
    )
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(), patterns=patterns, modifiers=modifier_map()
        )
    )
    assert_invalid(err)
    assert err.message == (
        f"Fulfillment pattern '{BASE_PATTERN_ID}' is in state 'draft'"
    )
    assert BASE_PATTERN_ID in (err.message or "")
    assert "draft" in (err.message or "")


@pytest.mark.parametrize("status", ["draft", "test", "retired"])
def test_archetype_validation__unpublished_variant_pattern_is_rejected_naming_pattern_and_state(
    status: str,
) -> None:
    patterns = pattern_map()
    patterns[VARIANT_PATTERN_ID] = pattern(
        VARIANT_PATTERN_ID,
        status=status,
        steps=[step("construct", name="Construction complete", ponr=True)],
    )
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(
                applicable_modifiers=("install", "buildRequired"),
                variants=(
                    variant(
                        VARIANT_PATTERN_ID,
                        condition=({"modifier": "buildRequired", "value": "yes"},),
                        override="Construction complete",
                    ),
                ),
            ),
            patterns=patterns,
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == (
        f"Fulfillment pattern '{VARIANT_PATTERN_ID}' is in state '{status}'"
    )
    assert VARIANT_PATTERN_ID in (err.message or "")
    assert status in (err.message or "")


def test_archetype_validation__unknown_pattern_is_rejected_naming_pattern() -> None:
    patterns = pattern_map()
    patterns[VARIANT_PATTERN_ID] = None
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(
                applicable_modifiers=("install", "buildRequired"),
                variants=(
                    variant(
                        VARIANT_PATTERN_ID,
                        condition=({"modifier": "buildRequired", "value": "yes"},),
                        override="Construction complete",
                    ),
                ),
            ),
            patterns=patterns,
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == (f"Fulfillment pattern '{VARIANT_PATTERN_ID}' does not exist")


def test_ponr_step__zero_ponr_steps_is_rejected_naming_pattern() -> None:
    no_ponr = pattern(
        "fp-none",
        steps=[step("a", name="One", ponr=False), step("b", name="Two", ponr=False)],
    )
    err = error_of(lambda: ponr_step(no_ponr, "fp-none"))
    assert_invalid(err)
    assert err.message == "Fulfillment pattern 'fp-none' has no PONR-flagged step"
    assert "fp-none" in (err.message or "")


def test_archetype_validation__zero_ponr_steps_is_rejected_naming_pattern() -> None:
    patterns = pattern_map()
    patterns[BASE_PATTERN_ID] = pattern(
        BASE_PATTERN_ID, steps=[step("design", name="Design", ponr=False)]
    )
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(), patterns=patterns, modifiers=modifier_map()
        )
    )
    assert_invalid(err)
    assert err.message == (
        f"Fulfillment pattern '{BASE_PATTERN_ID}' has no PONR-flagged step"
    )


def test_ponr_step__multiple_ponr_steps_is_rejected_naming_pattern_and_both_steps() -> (
    None
):
    two = pattern(
        "fp-two",
        steps=[
            step("first", name="First", ponr=True),
            step("second", name="Second", ponr=True),
        ],
    )
    err = error_of(lambda: ponr_step(two, "fp-two"))
    assert_invalid(err)
    assert err.message == (
        "Fulfillment pattern 'fp-two' has more than one PONR-flagged step: "
        "'first', 'second'"
    )


def test_archetype_validation__variant_pattern_with_two_ponr_steps_is_rejected() -> (
    None
):
    patterns = pattern_map()
    patterns[VARIANT_PATTERN_ID] = pattern(
        VARIANT_PATTERN_ID,
        steps=[
            step("first", name="First", ponr=True),
            step("second", name="Second", ponr=True),
        ],
    )
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(
                applicable_modifiers=("install", "buildRequired"),
                variants=(
                    variant(
                        VARIANT_PATTERN_ID,
                        condition=({"modifier": "buildRequired", "value": "yes"},),
                        override="First",
                    ),
                ),
            ),
            patterns=patterns,
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert VARIANT_PATTERN_ID in (err.message or "")
    assert "first" in (err.message or "")
    assert "second" in (err.message or "")


@pytest.mark.parametrize("name", [None, "", "   "])
def test_ponr_step__unnamed_ponr_step_is_rejected_naming_pattern_and_step(
    name: str | None,
) -> None:
    unnamed = pattern("fp-unnamed", steps=[step("activate", name=name, ponr=True)])
    err = error_of(lambda: ponr_step(unnamed, "fp-unnamed"))
    assert_invalid(err)
    assert err.message == (
        "Fulfillment pattern 'fp-unnamed' PONR-flagged step 'activate' has no name"
    )


def test_archetype_validation__unnamed_ponr_step_is_rejected_naming_pattern_and_step() -> (
    None
):
    patterns = pattern_map()
    patterns[BASE_PATTERN_ID] = pattern(
        BASE_PATTERN_ID, steps=[step("activate", name=None, ponr=True)]
    )
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(), patterns=patterns, modifiers=modifier_map()
        )
    )
    assert_invalid(err)
    assert err.message == (
        f"Fulfillment pattern '{BASE_PATTERN_ID}' PONR-flagged step 'activate' "
        "has no name"
    )


def test_ponr_step__returns_the_single_named_step_and_its_name() -> None:
    pat = pattern(
        BASE_PATTERN_ID,
        steps=[step("design", ponr=False), step("orbit", name="Orbit", ponr=True)],
    )
    found = ponr_step(pat, BASE_PATTERN_ID)
    assert found["id"] == "orbit"
    assert found["name"] == "Orbit"
    assert ponr_step_name(pat, BASE_PATTERN_ID) == "Orbit"


# -- milestone rule 4c --------------------------------------------------------------


def test_archetype_validation__default_milestone_mismatch_is_rejected_naming_all() -> (
    None
):
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(ponr_milestone="Install scheduled"),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == (
        f"ponrMilestone 'Install scheduled' does not match PONR step name "
        f"'Service activated' of pattern '{BASE_PATTERN_ID}'"
    )
    assert "Install scheduled" in (err.message or "")
    assert BASE_PATTERN_ID in (err.message or "")
    assert "Service activated" in (err.message or "")


def test_archetype_validation__variant_without_override_inherits_default_and_mismatches() -> (
    None
):
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(
                applicable_modifiers=("install", "buildRequired"),
                variants=(
                    variant(
                        VARIANT_PATTERN_ID,
                        condition=({"modifier": "buildRequired", "value": "yes"},),
                    ),
                ),
            ),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    message = err.message or ""
    assert "Service activated" in message
    assert VARIANT_PATTERN_ID in message
    assert "variant" in message.lower()
    assert "Construction complete" in message
    assert message == (
        f"Variant 0 (buildRequired=yes) ponrMilestone 'Service activated' does not "
        f"match PONR step name 'Construction complete' of pattern "
        f"'{VARIANT_PATTERN_ID}'"
    )


def test_archetype_validation__variant_override_mismatch_is_rejected_naming_all() -> (
    None
):
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(
                applicable_modifiers=("install", "buildRequired"),
                variants=(
                    variant(
                        VARIANT_PATTERN_ID,
                        condition=({"modifier": "buildRequired", "value": "yes"},),
                        override="Wrong milestone",
                    ),
                ),
            ),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    message = err.message or ""
    assert "Wrong milestone" in message
    assert VARIANT_PATTERN_ID in message
    assert "variant" in message.lower()
    assert "Construction complete" in message
    assert message == (
        f"Variant 0 (buildRequired=yes) ponrMilestone 'Wrong milestone' does not "
        f"match PONR step name 'Construction complete' of pattern "
        f"'{VARIANT_PATTERN_ID}'"
    )


def test_archetype_validation__matching_variant_override_is_accepted() -> None:
    validate_archetype_candidate(
        candidate(
            applicable_modifiers=("install", "buildRequired"),
            variants=(
                variant(
                    VARIANT_PATTERN_ID,
                    condition=({"modifier": "buildRequired", "value": "yes"},),
                    override="Construction complete",
                ),
            ),
        ),
        patterns=pattern_map(),
        modifiers=modifier_map(),
    )


def test_archetype_validation__valid_candidate_is_accepted() -> None:
    validate_archetype_candidate(
        candidate(),
        patterns=pattern_map(),
        modifiers=modifier_map(),
        other_active_pattern_refs=(),
    )


# -- applicable modifiers rule 4d ---------------------------------------------------


def test_archetype_validation__unknown_applicable_modifier_is_rejected_naming_code() -> (
    None
):
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(applicable_modifiers=("install", "magic")),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == "Modifier 'magic' does not exist"


def test_archetype_validation__retired_applicable_modifier_is_rejected_naming_code_and_state() -> (
    None
):
    modifiers = modifier_map()
    modifiers["install"] = enumerated("install", status="retired")
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(), patterns=pattern_map(), modifiers=modifiers
        )
    )
    assert_invalid(err)
    assert err.message == "Modifier 'install' is in state 'retired'"


# -- variant conditions rule 4e -----------------------------------------------------


def _condition_candidate(
    condition: tuple[dict[str, Any], ...],
    *,
    applicable_modifiers: tuple[str, ...] = ("install",),
) -> dict[str, Any]:
    return candidate(
        applicable_modifiers=applicable_modifiers,
        variants=(variant(BASE_PATTERN_ID, condition=condition),),
    )


def test_variant_conditions__empty_condition_is_rejected_naming_the_condition() -> None:
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(variants=(variant(BASE_PATTERN_ID, condition=()),)),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == "Variant 0 condition must contain at least one modifier pair"


def test_variant_conditions__non_applicable_modifier_is_rejected_naming_modifier_and_archetype() -> (
    None
):
    err = error_of(
        lambda: validate_archetype_candidate(
            _condition_candidate(
                ({"modifier": "delivery", "value": "onNet"},),
                applicable_modifiers=("install",),
            ),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == (
        "modifier 'delivery' is not applicable to archetype 'ship-and-bill'"
    )
    assert "delivery" in (err.message or "")
    assert "ship-and-bill" in (err.message or "")


def test_variant_conditions__integer_modifier_is_rejected_naming_modifier() -> None:
    err = error_of(
        lambda: validate_archetype_candidate(
            _condition_candidate(
                ({"modifier": "quantitySeat", "value": "5"},),
                applicable_modifiers=("install", "quantitySeat"),
            ),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == (
        "Modifier 'quantitySeat' is not enumerated and cannot be used in a variant "
        "condition (value '5')"
    )
    assert "quantitySeat" in (err.message or "")
    assert "'5'" in (err.message or "")


def test_variant_conditions__duplicate_modifier_in_condition_is_rejected() -> None:
    err = error_of(
        lambda: validate_archetype_candidate(
            _condition_candidate(
                (
                    {"modifier": "install", "value": "pro"},
                    {"modifier": "install", "value": "self"},
                ),
            ),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == (
        "Variant 0 condition declares modifier 'install' more than once"
    )


def test_variant_conditions__disallowed_value_is_rejected_naming_modifier_and_value() -> (
    None
):
    err = error_of(
        lambda: validate_archetype_candidate(
            _condition_candidate(({"modifier": "install", "value": "sneaky"},)),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == (
        "Variant 0 condition: Modifier 'install' value 'sneaky' is not allowed; "
        "allowed: self, pro, takeover, none"
    )
    assert "install" in (err.message or "")
    assert "sneaky" in (err.message or "")


def test_variant_conditions__valid_condition_is_accepted() -> None:
    validate_archetype_candidate(
        _condition_candidate(({"modifier": "install", "value": "pro"},)),
        patterns=pattern_map(),
        modifiers=modifier_map(),
    )


# -- disjointness rule 4f (truth table) ---------------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "overlaps", "shared"),
    [
        # shared modifier, same value -> overlap
        (
            [{"modifier": "buildRequired", "value": "yes"}],
            [{"modifier": "buildRequired", "value": "yes"}],
            True,
            ["buildRequired"],
        ),
        # shared modifier, different values -> disjoint
        (
            [{"modifier": "buildRequired", "value": "yes"}],
            [{"modifier": "buildRequired", "value": "no"}],
            False,
            [],
        ),
        # no shared modifier -> conditions can both match
        (
            [{"modifier": "buildRequired", "value": "yes"}],
            [{"modifier": "delivery", "value": "offNet"}],
            True,
            [],
        ),
        # narrower condition (superset) overlaps
        (
            [{"modifier": "buildRequired", "value": "yes"}],
            [
                {"modifier": "buildRequired", "value": "yes"},
                {"modifier": "delivery", "value": "offNet"},
            ],
            True,
            ["buildRequired"],
        ),
        # multi-pair conjunction: one shared pair equal -> overlap
        (
            [
                {"modifier": "buildRequired", "value": "yes"},
                {"modifier": "delivery", "value": "offNet"},
            ],
            [
                {"modifier": "buildRequired", "value": "yes"},
                {"modifier": "install", "value": "pro"},
            ],
            True,
            ["buildRequired"],
        ),
        # multi-pair conjunction: every pair accounted for, one shared pair differs -> disjoint
        (
            [
                {"modifier": "buildRequired", "value": "yes"},
                {"modifier": "delivery", "value": "offNet"},
            ],
            [
                {"modifier": "buildRequired", "value": "yes"},
                {"modifier": "delivery", "value": "onNet"},
            ],
            False,
            [],
        ),
        # multi-pair conjunction: second shared pair differs -> disjoint
        (
            [
                {"modifier": "buildRequired", "value": "yes"},
                {"modifier": "delivery", "value": "offNet"},
            ],
            [
                {"modifier": "buildRequired", "value": "no"},
                {"modifier": "delivery", "value": "offNet"},
            ],
            False,
            [],
        ),
    ],
)
def test_variant_conditions__pairwise_disjoint_truth_table(
    first: list[dict[str, Any]],
    second: list[dict[str, Any]],
    overlaps: bool,
    shared: list[str],
) -> None:
    applicable = ("install", "billingModel", "buildRequired", "delivery")
    candidate_definition = candidate(
        applicable_modifiers=applicable,
        variants=(
            variant(BASE_PATTERN_ID, condition=tuple(first)),
            variant(BASE_PATTERN_ID, condition=tuple(second)),
        ),
    )
    if not overlaps:
        validate_archetype_candidate(
            candidate_definition,
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
        return

    err = error_of(
        lambda: validate_archetype_candidate(
            candidate_definition,
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    message = err.message or ""
    assert "can both match" in message
    assert "Variant conditions 0" in message
    assert "and 1" in message
    if shared:
        assert "shared modifier" in message
        for code in shared:
            assert f"'{code}'" in message


def test_variant_conditions__overlap_message_names_both_conditions_and_shared_modifier() -> (
    None
):
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(
                applicable_modifiers=("install", "buildRequired", "delivery"),
                variants=(
                    variant(
                        BASE_PATTERN_ID,
                        condition=({"modifier": "buildRequired", "value": "yes"},),
                    ),
                    variant(
                        BASE_PATTERN_ID,
                        condition=(
                            {"modifier": "buildRequired", "value": "yes"},
                            {"modifier": "delivery", "value": "offNet"},
                        ),
                    ),
                ),
            ),
            patterns=pattern_map(),
            modifiers=modifier_map(),
        )
    )
    assert_invalid(err)
    assert err.message == (
        "Variant conditions 0 [buildRequired=yes] and 1 "
        "[buildRequired=yes, delivery=offNet] can both match "
        "(shared modifier: 'buildRequired')"
    )


def test_variant_conditions__disjoint_conditions_are_accepted() -> None:
    validate_archetype_candidate(
        candidate(
            applicable_modifiers=("install", "buildRequired"),
            variants=(
                variant(
                    BASE_PATTERN_ID,
                    condition=({"modifier": "buildRequired", "value": "yes"},),
                ),
                variant(
                    BASE_PATTERN_ID,
                    condition=({"modifier": "buildRequired", "value": "no"},),
                ),
            ),
        ),
        patterns=pattern_map(),
        modifiers=modifier_map(),
    )


# -- reservation rule 4g ------------------------------------------------------------


def test_archetype_validation__reusing_another_active_archetypes_base_pattern_is_rejected() -> (
    None
):
    refs = [
        {
            "archetype_id": OTHER_ARCHETYPE_ID,
            "code": "pure-service",
            "pattern_id": BASE_PATTERN_ID,
            "reference": "base",
        }
    ]
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(),
            patterns=pattern_map(),
            modifiers=modifier_map(),
            other_active_pattern_refs=refs,
        )
    )
    assert_invalid(err)
    assert err.message == (
        f"Fulfillment pattern '{BASE_PATTERN_ID}' is reserved by active "
        "archetype 'pure-service'"
    )
    assert BASE_PATTERN_ID in (err.message or "")
    assert "pure-service" in (err.message or "")


def test_archetype_validation__reusing_a_pattern_as_another_active_archetypes_variant_is_rejected() -> (
    None
):
    refs = [
        {
            "archetype_id": OTHER_ARCHETYPE_ID,
            "code": "shared-connectivity",
            "pattern_id": VARIANT_PATTERN_ID,
            "reference": "variant",
        }
    ]
    err = error_of(
        lambda: validate_archetype_candidate(
            candidate(
                applicable_modifiers=("install", "buildRequired"),
                variants=(
                    variant(
                        VARIANT_PATTERN_ID,
                        condition=({"modifier": "buildRequired", "value": "yes"},),
                        override="Construction complete",
                    ),
                ),
            ),
            patterns=pattern_map(),
            modifiers=modifier_map(),
            other_active_pattern_refs=refs,
        )
    )
    assert_invalid(err)
    assert err.message == (
        f"Fulfillment pattern '{VARIANT_PATTERN_ID}' is reserved by active "
        "archetype 'shared-connectivity'"
    )


def test_archetype_validation__candidates_own_duplicate_pattern_reference_is_not_rejected() -> (
    None
):
    validate_archetype_candidate(
        candidate(
            applicable_modifiers=("install",),
            variants=(
                variant(
                    BASE_PATTERN_ID,
                    condition=({"modifier": "install", "value": "pro"},),
                ),
            ),
        ),
        patterns=pattern_map(),
        modifiers=modifier_map(),
        other_active_pattern_refs=(),
    )


def test_archetype_validation__retired_candidate_skips_reservation() -> None:
    refs = [
        {
            "archetype_id": OTHER_ARCHETYPE_ID,
            "code": "pure-service",
            "pattern_id": BASE_PATTERN_ID,
            "reference": "base",
        }
    ]
    validate_archetype_candidate(
        candidate(status="retired"),
        patterns=pattern_map(),
        modifiers=modifier_map(),
        other_active_pattern_refs=refs,
    )


def test_archetype_validation__distinct_published_pattern_is_accepted() -> None:
    refs = [
        {
            "archetype_id": OTHER_ARCHETYPE_ID,
            "code": "pure-service",
            "pattern_id": OTHER_PATTERN_ID,
            "reference": "base",
        }
    ]
    validate_archetype_candidate(
        candidate(),
        patterns=pattern_map(),
        modifiers=modifier_map(),
        other_active_pattern_refs=refs,
    )


# -- declaration rules 1-4 (exact task 4.3 message strings) -------------------------


def _decl_defs() -> dict[str, dict[str, Any] | None]:
    return {
        "install": enumerated("install"),
        "billingModel": enumerated(
            "billingModel",
            allowed=(
                "flatRecurring",
                "tiered",
                "perSeat",
                "usage",
                "oneTime",
                "milestone",
            ),
        ),
        "quantitySeat": integer("quantitySeat"),
        "highAvailability": enumerated("highAvailability", allowed=("yes", "no")),
        "equipmentOwnership": enumerated(
            "equipmentOwnership", allowed=("rental", "byo", "purchase")
        ),
    }


def _archetype_def(
    *,
    code: str = "managed-hardware-service",
    status: str = "active",
    applicable: tuple[str, ...] = (
        "billingModel",
        "install",
        "quantitySeat",
        "highAvailability",
    ),
) -> dict[str, Any]:
    return {
        "code": code,
        "status": status,
        "applicable_modifiers": list(applicable),
    }


def _valid_declarations() -> list[dict[str, Any]]:
    return [
        {"modifier": "billingModel", "value": "usage"},
        {"modifier": "install", "value": "self"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "highAvailability", "value": "no"},
    ]


def _replace(
    declarations: list[dict[str, Any]], code: str, replacement: dict[str, Any]
) -> list[dict[str, Any]]:
    return [replacement if item["modifier"] == code else item for item in declarations]


def _declaration_error(
    archetype: Any,
    declarations: Any,
    *,
    archetype_definition: dict[str, Any] | None,
    modifier_definitions: dict[str, dict[str, Any] | None] | None = None,
) -> TmfApiError:
    def call() -> None:
        validate_declaration(
            archetype,
            declarations,
            archetype_definition=archetype_definition,
            modifier_definitions=(
                modifier_definitions
                if modifier_definitions is not None
                else _decl_defs()
            ),
        )

    return error_of(call)


def test_declaration__unknown_archetype_is_rejected_with_exact_message() -> None:
    err = _declaration_error(
        "smart-toaster", _valid_declarations(), archetype_definition=None
    )
    assert_invalid(err)
    assert err.message == "Archetype 'smart-toaster' does not exist"


def test_declaration__retired_archetype_is_rejected_with_exact_message() -> None:
    err = _declaration_error(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_def(status="retired"),
    )
    assert_invalid(err)
    assert err.message == ("Archetype 'managed-hardware-service' is in state 'retired'")


def test_declaration__missing_applicable_modifier_is_rejected_with_exact_message() -> (
    None
):
    missing_install = [
        item for item in _valid_declarations() if item["modifier"] != "install"
    ]
    err = _declaration_error(
        "managed-hardware-service",
        missing_install,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == (
        "modifier 'install' is required by archetype 'managed-hardware-service'"
    )


def test_declaration__non_applicable_modifier_is_rejected_with_exact_message() -> None:
    declarations = _replace(
        _valid_declarations(),
        "install",
        {"modifier": "equipmentOwnership", "value": "rental"},
    )
    view = _archetype_def(
        code="pure-service",
        applicable=("billingModel", "quantitySeat", "highAvailability"),
    )
    err = _declaration_error("pure-service", declarations, archetype_definition=view)
    assert_invalid(err)
    assert err.message == (
        "modifier 'equipmentOwnership' is not applicable to archetype 'pure-service'"
    )


def test_declaration__duplicate_modifier_is_rejected_with_exact_message() -> None:
    declarations = _valid_declarations() + [{"modifier": "install", "value": "pro"}]
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == "modifier 'install' is declared more than once"


def test_declaration__unknown_modifier_definition_is_rejected_with_exact_message() -> (
    None
):
    defs = _decl_defs()
    defs["install"] = None
    err = _declaration_error(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_def(),
        modifier_definitions=defs,
    )
    assert_invalid(err)
    assert err.message == "Modifier 'install' does not exist"


def test_declaration__retired_modifier_definition_is_rejected_with_exact_message() -> (
    None
):
    defs = _decl_defs()
    defs["install"] = enumerated("install", status="retired")
    err = _declaration_error(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_def(),
        modifier_definitions=defs,
    )
    assert_invalid(err)
    assert err.message == "Modifier 'install' is in state 'retired'"


def test_declaration__disallowed_enumerated_value_is_rejected_with_exact_message() -> (
    None
):
    declarations = _replace(
        _valid_declarations(),
        "install",
        {"modifier": "install", "value": "sneaky"},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == (
        "Modifier 'install' value 'sneaky' is not allowed; "
        "allowed: self, pro, takeover, none"
    )


def test_declaration__enumerated_modifier_with_bounds_is_a_shape_mismatch() -> None:
    declarations = _replace(
        _valid_declarations(),
        "install",
        {"modifier": "install", "minimum": 1, "maximum": 2},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert (
        err.message == "Modifier 'install' must declare a value (enumerated modifier)"
    )


def test_declaration__integer_modifier_with_value_is_a_shape_mismatch() -> None:
    declarations = _replace(
        _valid_declarations(),
        "quantitySeat",
        {"modifier": "quantitySeat", "value": "5"},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == (
        "Modifier 'quantitySeat' must declare minimum and maximum (integer modifier)"
    )


def test_declaration__integer_modifier_missing_bound_is_rejected() -> None:
    declarations = _replace(
        _valid_declarations(),
        "quantitySeat",
        {"modifier": "quantitySeat", "minimum": 1},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == "Modifier 'quantitySeat' requires both minimum and maximum"


def test_declaration__integer_modifier_minimum_above_maximum_is_rejected() -> None:
    declarations = _replace(
        _valid_declarations(),
        "quantitySeat",
        {"modifier": "quantitySeat", "minimum": 100, "maximum": 10},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == (
        "Modifier 'quantitySeat' bounds minimum 100 maximum 10 are invalid"
    )


@pytest.mark.parametrize(("minimum", "maximum"), [(1, 10001), (0, 50)])
def test_declaration__bounds_outside_the_definition_are_rejected_with_exact_message(
    minimum: int, maximum: int
) -> None:
    declarations = _replace(
        _valid_declarations(),
        "quantitySeat",
        {"modifier": "quantitySeat", "minimum": minimum, "maximum": maximum},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == (
        f"Modifier 'quantitySeat' bounds minimum {minimum} maximum {maximum} "
        "are outside the definition bounds minimum 1 maximum 10000"
    )


def test_declaration__integer_definition_without_bounds_is_rejected() -> None:
    defs = _decl_defs()
    defs["quantitySeat"] = integer("quantitySeat", minimum=None, maximum=None)
    err = _declaration_error(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_def(),
        modifier_definitions=defs,
    )
    assert_invalid(err)
    assert err.message == "Modifier 'quantitySeat' definition has no integer bounds"


def test_declaration__unsupported_value_type_is_rejected_naming_modifier() -> None:
    defs = _decl_defs()
    assert defs["install"] is not None
    defs["install"] = {
        "code": "install",
        "status": "active",
        "value_type": "weird",
        "allowed_values": [],
        "minimum": None,
        "maximum": None,
    }
    err = _declaration_error(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_def(),
        modifier_definitions=defs,
    )
    assert_invalid(err)
    assert err.message == "Modifier 'install' has unsupported valueType 'weird'"


@pytest.mark.parametrize(
    "code",
    [
        "Managed-Hardware-Service",
        "managed hardware",
        "1shared",
        "managed_hardware",
        "a" + "b" * 64,
    ],
)
def test_declaration__malformed_archetype_code_is_rejected_naming_archetype(
    code: str,
) -> None:
    err = _declaration_error(
        code,
        _valid_declarations(),
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert "archetype" in (err.message or "")
    assert code in (err.message or "")
    assert err.message == (f"archetype '{code}' must match ^[a-z][a-z0-9-]{{0,63}}$")


def test_declaration__missing_archetype_is_rejected_naming_archetype() -> None:
    for archetype in (None, ""):
        err = _declaration_error(
            archetype,
            _valid_declarations(),
            archetype_definition=_archetype_def(),
        )
        assert_invalid(err)
        assert err.message == "archetype is required"


@pytest.mark.parametrize("declarations", [None, []])
def test_declaration__empty_modifiers_is_rejected_naming_modifiers(
    declarations: list[dict[str, Any]] | None,
) -> None:
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == "modifiers must contain at least one declaration"


def test_declaration__more_than_twenty_declarations_is_rejected() -> None:
    declarations = _valid_declarations() + [
        {"modifier": f"modifier{i}", "value": "x"} for i in range(17)
    ]
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_def(),
    )
    assert_invalid(err)
    assert err.message == "modifiers must contain at most 20 declarations"


def test_declaration__valid_declaration_passes_and_problem_is_none() -> None:
    definitions = _decl_defs()
    view = _archetype_def()
    assert (
        declaration_problem(
            "managed-hardware-service",
            _valid_declarations(),
            archetype_definition=view,
            modifier_definitions=definitions,
        )
        is None
    )
    validate_declaration(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=view,
        modifier_definitions=definitions,
    )


def test_declaration__accepts_parsed_modifier_declaration_views() -> None:
    views = [
        ModifierDeclarationView(modifier="billingModel", value="usage"),
        ModifierDeclarationView(modifier="install", value="self"),
        ModifierDeclarationView(modifier="quantitySeat", minimum=1, maximum=50),
        ModifierDeclarationView(modifier="highAvailability", value="no"),
    ]
    assert (
        declaration_problem(
            "managed-hardware-service",
            views,
            archetype_definition=_archetype_def(),
            modifier_definitions=_decl_defs(),
        )
        is None
    )


# -- candidate-vs-active-declaration evaluation ------------------------------------


def _spec_view(
    spec_id: str,
    archetype: str | None,
    declarations: list[dict[str, Any]],
) -> ProductSpecView:
    modifiers = tuple(
        ModifierDeclarationView(
            modifier=item["modifier"],
            value=item.get("value"),
            minimum=item.get("minimum"),
            maximum=item.get("maximum"),
        )
        for item in declarations
    )
    return ProductSpecView(
        id=spec_id,
        lifecycle_status="active",
        archetype=archetype,
        modifiers=modifiers,
    )


def test_candidate_declarations__archetype_candidate_keeps_valid_active_spec() -> None:
    view = _archetype_def()
    spec = _spec_view("ps-1", "managed-hardware-service", _valid_declarations())
    validate_archetype_candidate_declarations(
        view,
        (spec,),
        modifier_definitions=_decl_defs(),
    )


def test_candidate_declarations__archetype_edit_invalidating_active_spec_is_409_naming_version() -> (
    None
):
    # Remove `install` from applicable modifiers while ps-1 declares it.
    candidate_view = _archetype_def(
        applicable=("billingModel", "quantitySeat", "highAvailability")
    )
    spec = _spec_view("ps-1", "managed-hardware-service", _valid_declarations())
    err = error_of(
        lambda: validate_archetype_candidate_declarations(
            candidate_view,
            (spec,),
            modifier_definitions=_decl_defs(),
        )
    )
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert "ps-1" in (err.message or "")
    assert "modifier 'install' is not applicable" in (err.message or "")


def test_candidate_declarations__archetype_retirement_with_active_spec_is_409_naming_version() -> (
    None
):
    candidate_view = _archetype_def(status="retired")
    spec = _spec_view("ps-1", "managed-hardware-service", _valid_declarations())
    err = error_of(
        lambda: validate_archetype_candidate_declarations(
            candidate_view,
            (spec,),
            modifier_definitions=_decl_defs(),
        )
    )
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert "ps-1" in (err.message or "")
    assert "managed-hardware-service" in (err.message or "")
    assert "retired" in (err.message or "")


def test_candidate_declarations__legacy_active_row_without_declaration_is_ignored() -> (
    None
):
    legacy = ProductSpecView(
        id="ps-legacy", lifecycle_status="active", archetype=None, modifiers=()
    )
    candidate_view = _archetype_def(status="retired")
    validate_archetype_candidate_declarations(
        candidate_view,
        (legacy,),
        modifier_definitions=_decl_defs(),
    )


def test_candidate_declarations__empty_active_specs_is_no_active_declarations() -> None:
    validate_active_declarations(
        (),
        archetypes={"managed-hardware-service": _archetype_def()},
        modifiers=_decl_defs(),
    )


def test_candidate_declarations__modifier_retirement_blocked_by_active_archetype() -> (
    None
):
    applying = [{"id": OTHER_ARCHETYPE_ID, "code": "managed-hardware-service"}]
    err = error_of(lambda: validate_modifier_retirement("install", applying))
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert "managed-hardware-service" in (err.message or "")
    assert err.message == (
        "Modifier 'install' is referenced by active archetype "
        "'managed-hardware-service'"
    )


def test_candidate_declarations__modifier_retirement_without_active_archetype_passes() -> (
    None
):
    validate_modifier_retirement("install", [])


def test_candidate_declarations__allowed_values_edit_blocked_by_active_archetype_condition() -> (
    None
):
    pairs = [
        {
            "archetype_id": OTHER_ARCHETYPE_ID,
            "code": "managed-hardware-service",
            "modifier": "install",
            "value": "pro",
        }
    ]
    err = error_of(
        lambda: validate_modifier_allowed_values_edit(
            "install", ["self", "takeover", "none"], pairs
        )
    )
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert "managed-hardware-service" in (err.message or "")
    assert "install" in (err.message or "")
    assert "pro" in (err.message or "")
    assert err.message == (
        "Modifier 'install' value 'pro' is used by active archetype "
        "'managed-hardware-service' variant condition"
    )


def test_candidate_declarations__allowed_values_edit_removing_unused_value_passes() -> (
    None
):
    pairs = [
        {
            "archetype_id": OTHER_ARCHETYPE_ID,
            "code": "managed-hardware-service",
            "modifier": "install",
            "value": "pro",
        }
    ]
    validate_modifier_allowed_values_edit("install", ["self", "pro", "takeover"], pairs)


def test_candidate_declarations__allowed_values_edit_ignores_other_modifiers_conditions() -> (
    None
):
    pairs = [
        {
            "archetype_id": OTHER_ARCHETYPE_ID,
            "code": "managed-hardware-service",
            "modifier": "delivery",
            "value": "partner",
        }
    ]
    validate_modifier_allowed_values_edit("install", ["self", "pro"], pairs)


def _modifier_candidate(
    *,
    code: str = "install",
    value_type: str = "enumerated",
    allowed_values: list[str] | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
    status: str = "active",
) -> dict[str, Any]:
    return {
        "code": code,
        "name": code.title(),
        "status": status,
        "value_type": value_type,
        "allowed_values": allowed_values if allowed_values is not None else [],
        "minimum": minimum,
        "maximum": maximum,
    }


def test_candidate_declarations__modifier_allowed_value_removal_invalidates_active_spec() -> (
    None
):
    candidate_install = _modifier_candidate(allowed_values=["pro", "takeover", "none"])
    spec = _spec_view("ps-1", "managed-hardware-service", _valid_declarations())
    err = error_of(
        lambda: validate_modifier_candidate_declarations(
            candidate_install,
            (spec,),
            archetype_definitions={"managed-hardware-service": _archetype_def()},
            modifier_definitions=_decl_defs(),
        )
    )
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert "ps-1" in (err.message or "")
    assert "Modifier 'install' value 'self' is not allowed" in (err.message or "")


def test_candidate_declarations__modifier_unused_value_removal_keeps_active_spec_valid() -> (
    None
):
    candidate_install = _modifier_candidate(allowed_values=["self", "pro", "takeover"])
    spec = _spec_view("ps-1", "managed-hardware-service", _valid_declarations())
    validate_modifier_candidate_declarations(
        candidate_install,
        (spec,),
        archetype_definitions={"managed-hardware-service": _archetype_def()},
        modifier_definitions=_decl_defs(),
    )


def test_candidate_declarations__integer_bound_edit_invalidating_active_spec_is_409_naming_version() -> (
    None
):
    candidate_quantity = _modifier_candidate(
        code="quantitySeat",
        value_type="integer",
        minimum=1,
        maximum=10,
    )
    spec = _spec_view("ps-1", "managed-hardware-service", _valid_declarations())
    err = error_of(
        lambda: validate_modifier_candidate_declarations(
            candidate_quantity,
            (spec,),
            archetype_definitions={"managed-hardware-service": _archetype_def()},
            modifier_definitions=_decl_defs(),
        )
    )
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert "ps-1" in (err.message or "")
    assert "outside the definition bounds minimum 1 maximum 10" in (err.message or "")


def test_candidate_declarations__integer_bound_edit_without_active_spec_is_unblocked_locally() -> (
    None
):
    # Integer modifiers cannot appear in variant conditions, so their bound
    # edits are guarded only by the active-specification check (empty here).
    candidate_quantity = _modifier_candidate(
        code="quantitySeat",
        value_type="integer",
        minimum=1,
        maximum=10,
    )
    validate_modifier_candidate_declarations(
        candidate_quantity,
        (),
        archetype_definitions={"managed-hardware-service": _archetype_def()},
        modifier_definitions=_decl_defs(),
    )


def test_candidate_declarations__modifier_retirement_invalidates_active_spec() -> None:
    candidate_install = _modifier_candidate(status="retired")
    spec = _spec_view("ps-1", "managed-hardware-service", _valid_declarations())
    err = error_of(
        lambda: validate_modifier_candidate_declarations(
            candidate_install,
            (spec,),
            archetype_definitions={"managed-hardware-service": _archetype_def()},
            modifier_definitions=_decl_defs(),
        )
    )
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert "ps-1" in (err.message or "")
    assert "Modifier 'install' is in state 'retired'" in (err.message or "")


# -- registry status transitions ----------------------------------------------------


def test_status__active_to_retired_is_a_retirement() -> None:
    assert (
        evaluate_status_change("active", "retired", kind="Archetype", code="a") is True
    )


def test_status__same_status_reapplication_is_a_noop() -> None:
    assert (
        evaluate_status_change("active", "active", kind="Archetype", code="a") is False
    )
    assert (
        evaluate_status_change("retired", "retired", kind="Modifier", code="m") is False
    )
    assert evaluate_status_change("active", None, kind="Archetype", code="a") is False
    assert evaluate_status_change("retired", None, kind="Archetype", code="a") is False


def test_status__retired_to_active_is_refused_as_409_naming_the_definition() -> None:
    err = error_of(
        lambda: evaluate_status_change(
            "retired", "active", kind="Archetype", code="pure-service"
        )
    )
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert err.message == (
        "Archetype 'pure-service' is in state 'retired' and cannot be changed to "
        "'active'"
    )
    assert "pure-service" in (err.message or "")
    assert "retired" in (err.message or "")
    assert "active" in (err.message or "")


def test_status__modifier_reactivation_names_the_modifier() -> None:
    err = error_of(
        lambda: evaluate_status_change(
            "retired", "active", kind="Modifier", code="install"
        )
    )
    assert err.kind is TmfErrorKind.STATE_CONFLICT
    assert "Modifier 'install'" in (err.message or "")


def test_status__unknown_target_status_is_rejected_as_400() -> None:
    err = error_of(
        lambda: evaluate_status_change("active", "draft", kind="Archetype", code="a")
    )
    assert_invalid(err)
    assert err.message == "Archetype status must be 'active' or 'retired'"
