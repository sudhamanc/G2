"""Unit tests for the pure domain logic (tasks 3.1–3.3).

No I/O, no AWS — the lifecycle state machine, versioning/slug derivation,
characteristic + service-link validation and the merge-patch allowlist.
"""

from __future__ import annotations

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from pydantic import ValidationError

from product_catalog import domain
from product_catalog.service_catalog_client import ArchetypeView, ModifierView

# --------------------------------------------------------------------------
# 3.1 — Lifecycle state machine
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("current", "target"),
    [("draft", "test"), ("test", "active"), ("active", "retired")],
)
def test_allowed_transitions_succeed(current: str, target: str) -> None:
    domain.validate_lifecycle_transition(current, target)  # no raise


@pytest.mark.parametrize(
    ("current", "target"),
    [
        ("draft", "active"),  # skip
        ("draft", "retired"),  # skip to terminal
        ("draft", "draft"),  # no-op
        ("test", "draft"),  # backwards
        ("test", "test"),  # no-op
        ("test", "retired"),  # skip
        ("active", "draft"),  # backwards
        ("active", "test"),  # backwards
        ("active", "active"),  # no-op
        ("retired", "draft"),  # terminal
        ("retired", "test"),  # terminal
        ("retired", "active"),  # terminal — cannot reactivate
        ("retired", "retired"),  # terminal no-op
    ],
)
def test_disallowed_transitions_raise_409_naming_current_and_target(
    current: str, target: str
) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_lifecycle_transition(current, target)
    err = exc_info.value
    assert err.kind == TmfErrorKind.STATE_CONFLICT
    assert err.reason == "StateConflict"
    assert err.message is not None
    assert f"{current} -> {target}" in err.message


def test_retired_is_terminal() -> None:
    assert domain.ALLOWED_TRANSITIONS["retired"] == set()


def test_validate_transition_target_accepts_the_four_states() -> None:
    for state in ("draft", "test", "active", "retired"):
        assert domain.validate_transition_target(state) == state


@pytest.mark.parametrize("target", ["bogus", "", "DRAFT", None, 42])
def test_validate_transition_target_rejects_non_states_with_400(target: object) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_transition_target(target)
    assert exc_info.value.kind == TmfErrorKind.VALIDATION


# --------------------------------------------------------------------------
# 3.1 — Versioning / slug derivation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("family_name", "expected"),
    [
        ("OTT Security + DIA Bundle", "ott-security-dia-bundle"),
        ("Simple", "simple"),
        ("  Padded   Name  ", "padded-name"),
        ("Multi---Dash", "multi-dash"),
        ("ALLCAPS", "allcaps"),
        ("with_underscore", "with-underscore"),  # _ is non-[a-z0-9] → -
        ("Câble Telco", "cable-telco"),
    ],
)
def test_slug_derivation(family_name: str, expected: str) -> None:
    assert domain.slug(family_name) == expected


def test_derive_family_key_is_the_slug() -> None:
    assert (
        domain.derive_family_key("OTT Security + DIA Bundle")
        == "ott-security-dia-bundle"
    )


def test_next_version_number_increments_max() -> None:
    assert domain.next_version_number(0) == 1
    assert domain.next_version_number(3) == 4


# --------------------------------------------------------------------------
# 3.2 — Characteristic-definition validation
# --------------------------------------------------------------------------


def _char(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {"name": "bandwidthMbps", "valueType": "integer"}
    base.update(overrides)
    return base


def test_valid_characteristic_passes() -> None:
    domain.validate_characteristics(
        [
            _char(
                required=True,
                cardinality={"min": 1, "max": 1},
                constraints={"minValue": 10, "maxValue": 1000},
            )
        ]
    )


def test_unsupported_value_type_rejected_naming_characteristic() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_characteristics([_char(valueType="image")])
    err = exc_info.value
    assert err.kind == TmfErrorKind.VALIDATION
    assert "bandwidthMbps" in (err.message or "")
    assert "image" in (err.message or "")


@pytest.mark.parametrize("value_type", ["string", "integer", "decimal", "boolean"])
def test_supported_value_types_pass(value_type: str) -> None:
    domain.validate_characteristics([_char(valueType=value_type)])


def test_min_greater_than_max_cardinality_rejected() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_characteristics([_char(cardinality={"min": 10, "max": 1})])
    assert exc_info.value.kind == TmfErrorKind.VALIDATION
    assert "bandwidthMbps" in (exc_info.value.message or "")


def test_negative_min_cardinality_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics([_char(cardinality={"min": -1, "max": 5})])


def test_zero_max_cardinality_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics([_char(cardinality={"min": 0, "max": 0})])


def test_null_max_cardinality_means_unbounded() -> None:
    domain.validate_characteristics([_char(cardinality={"min": 0, "max": None})])


def test_numeric_bound_on_string_rejected() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_characteristics(
            [_char(valueType="string", constraints={"minValue": 1})]
        )
    assert exc_info.value.kind == TmfErrorKind.VALIDATION
    assert "bandwidthMbps" in (exc_info.value.message or "")


def test_numeric_bound_on_boolean_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics(
            [_char(valueType="boolean", constraints={"maxValue": 1})]
        )


def test_min_value_greater_than_max_value_rejected() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_characteristics(
            [_char(constraints={"minValue": 100, "maxValue": 10})]
        )
    assert exc_info.value.kind == TmfErrorKind.VALIDATION
    assert "bandwidthMbps" in (exc_info.value.message or "")


def test_empty_allowed_values_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics(
            [_char(valueType="string", constraints={"allowedValues": []})]
        )


def test_non_empty_allowed_values_pass() -> None:
    domain.validate_characteristics(
        [_char(valueType="string", constraints={"allowedValues": ["a", "b"]})]
    )


def test_duplicate_characteristic_name_rejected() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_characteristics([_char(), _char(description="x")])
    assert exc_info.value.kind == TmfErrorKind.VALIDATION
    assert "bandwidthMbps" in (exc_info.value.message or "")


def test_empty_characteristic_name_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics([_char(name="  ")])


def test_non_object_characteristic_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics(["not-an-object"])


# --------------------------------------------------------------------------
# 3.2 — Service-link validation
# --------------------------------------------------------------------------


def _link(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "serviceSpecification": {"id": "ss-1"},
        "role": "CFS",
    }
    base.update(overrides)
    return base


def test_valid_link_passes() -> None:
    domain.validate_service_links([_link()])


def test_link_with_href_only_passes() -> None:
    domain.validate_service_links(
        [_link(serviceSpecification={"href": "https://example.com/ss/1"})]
    )


@pytest.mark.parametrize("role", ["CFS", "RFS"])
def test_valid_roles_pass(role: str) -> None:
    domain.validate_service_links([_link(role=role)])


def test_empty_link_reference_rejected() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_service_links([_link(serviceSpecification={"id": "  "})])
    assert exc_info.value.kind == TmfErrorKind.VALIDATION


def test_missing_link_reference_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_service_links([_link(serviceSpecification={})])


def test_unknown_role_rejected() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_service_links([_link(role="XFS")])
    assert exc_info.value.kind == TmfErrorKind.VALIDATION
    assert "XFS" in (exc_info.value.message or "")


def test_non_object_link_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_service_links(["not-an-object"])


# --------------------------------------------------------------------------
# 3.3 — Merge-patch allowlist (pure parts)
# --------------------------------------------------------------------------


def test_mutable_fields_allowlist() -> None:
    assert domain.MUTABLE_FIELDS == {
        "name",
        "description",
        "validFrom",
        "validTo",
        "characteristics",
        "serviceLinks",
        "lifecycleStatus",
    }


def test_immutable_after_creation_fields() -> None:
    assert domain.IMMUTABLE_AFTER_CREATION == {
        "familyName",
        "version",
        "environment",
        "id",
        "href",
        "createdAt",
        "updatedAt",
    }


def test_content_fields_exclude_lifecycle_status() -> None:
    assert domain.CONTENT_FIELDS == {
        "name",
        "description",
        "validFrom",
        "validTo",
        "characteristics",
        "serviceLinks",
    }
    assert "lifecycleStatus" not in domain.CONTENT_FIELDS
    # The effective dates are a subset of the content fields (editable only
    # while draft/test; a change on active/retired is a 409).
    assert domain.EFFECTIVE_DATE_FIELDS <= domain.CONTENT_FIELDS


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ({"name"}, True),
        ({"description"}, True),
        ({"characteristics"}, True),
        ({"serviceLinks"}, True),
        ({"lifecycleStatus"}, False),  # transition alone is not a content edit
        ({"lifecycleStatus", "name"}, True),
        ({"familyName"}, False),  # not a content field (it is an unknown key)
        (set(), False),
    ],
)
def test_is_content_edit(keys: set[str], expected: bool) -> None:
    assert domain.is_content_edit(keys) is expected


def test_non_numeric_min_value_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics([_char(constraints={"minValue": "ten"})])


def test_non_object_cardinality_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics([_char(cardinality="not-an-object")])


def test_non_object_constraints_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics([_char(constraints="not-an-object")])


def test_non_boolean_required_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_characteristics([_char(required="yes")])


def test_non_object_service_specification_rejected() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_service_links(
            [{"serviceSpecification": "not-an-object", "role": "CFS"}]
        )


# --------------------------------------------------------------------------
# 3.2 — Service-link reference type validation (test-3)
# --------------------------------------------------------------------------


def test_non_string_atype_in_service_spec_ref_rejected() -> None:
    # Repro from test-3: {"@type": [], "href": "0"} must be rejected, not
    # silently dropped by the repository mapping.
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_service_links(
            [{"serviceSpecification": {"@type": [], "href": "0"}, "role": "CFS"}]
        )
    assert exc_info.value.kind == TmfErrorKind.VALIDATION
    assert "@type" in (exc_info.value.message or "")


def test_non_string_id_in_service_spec_ref_rejected() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_service_links(
            [{"serviceSpecification": {"id": []}, "role": "CFS"}]
        )
    assert exc_info.value.kind == TmfErrorKind.VALIDATION
    assert "id" in (exc_info.value.message or "")


def test_non_string_href_in_service_spec_ref_rejected() -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_service_links(
            [{"serviceSpecification": {"href": 123}, "role": "CFS"}]
        )
    assert exc_info.value.kind == TmfErrorKind.VALIDATION
    assert "href" in (exc_info.value.message or "")


def test_string_reference_fields_still_pass() -> None:
    # A well-formed reference (string @type/id/href) is unaffected.
    domain.validate_service_links(
        [
            {
                "serviceSpecification": {
                    "@type": "ServiceSpecification",
                    "id": "ss-1",
                    "href": "https://example.com/ss/1",
                },
                "role": "CFS",
            }
        ]
    )


# --------------------------------------------------------------------------
# 4.3 — Archetype + modifier declaration validation domain
# --------------------------------------------------------------------------

_ALL_EIGHT_MODIFIERS = (
    "siteBound",
    "equipmentOwnership",
    "delivery",
    "buildRequired",
    "billingModel",
    "install",
    "highAvailability",
    "quantitySeat",
)


def _archetype_view(
    *,
    code: str = "managed-hardware-service",
    status: str = "active",
    applicable_modifiers: tuple[str, ...] = _ALL_EIGHT_MODIFIERS,
) -> ArchetypeView:
    return ArchetypeView(
        code=code,
        status=status,
        applicable_modifiers=applicable_modifiers,
        ponr_milestone="Service activated",
    )


def _modifier_views(
    *,
    install_status: str = "active",
    install_allowed: tuple[str, ...] = ("self", "pro", "takeover", "none"),
    quantity_status: str = "active",
    quantity_min: int = 1,
    quantity_max: int = 10000,
    include_install: bool = True,
) -> tuple[ModifierView, ...]:
    views = [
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
            code="highAvailability",
            status="active",
            value_type="enumerated",
            allowed_values=("yes", "no"),
        ),
        ModifierView(
            code="quantitySeat",
            status=quantity_status,
            value_type="integer",
            allowed_values=(),
            minimum=quantity_min,
            maximum=quantity_max,
        ),
    ]
    if include_install:
        views.insert(
            5,
            ModifierView(
                code="install",
                status=install_status,
                value_type="enumerated",
                allowed_values=install_allowed,
            ),
        )
    return tuple(views)


def _valid_declarations() -> list[dict[str, object]]:
    return [
        {"modifier": "siteBound", "value": "yes"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "install", "value": "self"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
    ]


def _normalised_valid_declarations() -> list[dict[str, object]]:
    return [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "buildRequired", "value": "no"},
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "highAvailability", "value": "no"},
        {"modifier": "install", "value": "self"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "siteBound", "value": "yes"},
    ]


def _replace_declaration(
    declarations: list[dict[str, object]],
    code: str,
    replacement: dict[str, object],
) -> list[dict[str, object]]:
    return [replacement if item["modifier"] == code else item for item in declarations]


def _declaration_error(
    archetype: object,
    modifiers: object,
    *,
    archetype_definition: ArchetypeView | None,
    modifier_definitions: tuple[ModifierView, ...] | None = None,
) -> TmfApiError:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_declaration(
            archetype,
            modifiers,
            archetype_definition=archetype_definition,
            modifier_definitions=(
                modifier_definitions
                if modifier_definitions is not None
                else _modifier_views()
            ),
        )
    return exc_info.value


# -- Closed Pydantic declaration models -------------------------------------


def test_modifier_declaration_accepts_enumerated_and_integer_shapes() -> None:
    enumerated = domain.ModifierDeclaration.model_validate(
        {"modifier": "install", "value": "self"}
    )
    assert enumerated.modifier == "install"
    assert enumerated.value == "self"
    assert enumerated.minimum is None
    assert enumerated.maximum is None

    integer = domain.ModifierDeclaration.model_validate(
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50}
    )
    assert integer.modifier == "quantitySeat"
    assert integer.minimum == 1
    assert integer.maximum == 50
    assert integer.value is None


@pytest.mark.parametrize(
    "payload",
    [
        {"modifier": "install", "value": "self", "extra": 1},
        {"modifier": "install", "value": "self", "minimum": 1},
        {"modifier": "install", "value": "self", "minimum": 1, "maximum": 2},
        {"modifier": "quantitySeat"},
        {"modifier": "install", "value": "self", "maximum": 2},
    ],
)
def test_modifier_declaration_rejects_unknown_and_mixed_shapes(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        domain.ModifierDeclaration.model_validate(payload)


def test_modifier_declaration_rejects_unknown_key_naming_it() -> None:
    with pytest.raises(ValidationError) as exc_info:
        domain.ModifierDeclaration.model_validate(
            {"modifier": "install", "value": "self", "extra": 1}
        )
    assert "extra" in str(exc_info.value)


@pytest.mark.parametrize(
    "payload",
    [
        {"modifier": "install", "value": None},
        {"modifier": "quantitySeat", "minimum": None, "maximum": 5},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": None},
        {"modifier": None, "value": "self"},
        {"modifier": "install", "value": "self", "minimum": None},
    ],
)
def test_modifier_declaration_rejects_null_values(payload: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        domain.ModifierDeclaration.model_validate(payload)


@pytest.mark.parametrize(
    "bounds",
    [
        {"minimum": "1", "maximum": 5},
        {"minimum": 1.0, "maximum": 5},
        {"minimum": True, "maximum": 5},
        {"minimum": 1, "maximum": False},
    ],
)
def test_modifier_declaration_rejects_non_integer_bounds(
    bounds: dict[str, object],
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        domain.ModifierDeclaration.model_validate(
            {"modifier": "quantitySeat", **bounds}
        )
    assert "quantitySeat" in str(exc_info.value)


def test_modifier_declaration_rejects_inverted_bounds_naming_modifier() -> None:
    with pytest.raises(ValidationError) as exc_info:
        domain.ModifierDeclaration.model_validate(
            {"modifier": "quantitySeat", "minimum": 100, "maximum": 10}
        )
    message = str(exc_info.value)
    assert "quantitySeat" in message
    assert "bounds minimum 100 maximum 10 are invalid" in message


def test_modifier_declaration_rejects_missing_bound_naming_modifier() -> None:
    with pytest.raises(ValidationError) as exc_info:
        domain.ModifierDeclaration.model_validate(
            {"modifier": "quantitySeat", "minimum": 1}
        )
    message = str(exc_info.value)
    assert "quantitySeat" in message
    assert "requires both minimum and maximum" in message


def test_archetype_declaration_accepts_a_closed_valid_declaration() -> None:
    declaration = domain.ArchetypeDeclaration.model_validate(
        {
            "archetype": "managed-hardware-service",
            "modifiers": _valid_declarations(),
        }
    )
    assert declaration.archetype == "managed-hardware-service"
    assert {item.modifier for item in declaration.modifiers} == set(
        _ALL_EIGHT_MODIFIERS
    )


@pytest.mark.parametrize(
    "archetype",
    [
        "Managed-Hardware-Service",
        "managed hardware",
        "1shared",
        "managed_hardware",
        "a" + "b" * 64,
        "",
        None,
    ],
)
def test_archetype_declaration_rejects_malformed_archetype_code(
    archetype: object,
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        domain.ArchetypeDeclaration.model_validate(
            {"archetype": archetype, "modifiers": _valid_declarations()}
        )
    assert "archetype" in str(exc_info.value)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "archetype": "pure-service",
                "modifiers": [
                    {"modifier": "billingModel", "value": "usage"},
                    {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
                    {"modifier": "highAvailability", "value": "no"},
                ],
                "status": "active",
            },
            "status",
        ),
        (
            {"archetype": "pure-service", "modifiers": []},
            "modifiers",
        ),
        (
            {"archetype": "pure-service"},
            "modifiers",
        ),
        (
            {
                "archetype": "pure-service",
                "modifiers": [
                    {"modifier": "billingModel", "value": "usage"},
                    {"modifier": "billingModel", "value": "usage"},
                ],
            },
            "billingModel",
        ),
        (
            {
                "archetype": "pure-service",
                "modifiers": [
                    {"modifier": "billingModel", "value": "usage", "extra": 1}
                ],
            },
            "extra",
        ),
        (
            {
                "archetype": "pure-service",
                "modifiers": [
                    {"modifier": f"modifier{i}", "value": "x"} for i in range(21)
                ],
            },
            "modifiers",
        ),
    ],
)
def test_archetype_declaration_rejects_unknown_null_duplicate_and_oversized(
    payload: dict[str, object], expected: str
) -> None:
    with pytest.raises(ValidationError) as exc_info:
        domain.ArchetypeDeclaration.model_validate(payload)
    assert expected in str(exc_info.value)


# -- Archetype code pattern -------------------------------------------------


@pytest.mark.parametrize(
    "code",
    ["a", "managed-hardware-service", "a" + "b" * 63],
)
def test_validate_archetype_code_accepts_valid_codes(code: str) -> None:
    assert domain.validate_archetype_code(code) == code


@pytest.mark.parametrize(
    "code",
    [
        "Managed-Hardware-Service",
        "managed hardware",
        "1shared",
        "managed_hardware",
        "a" + "b" * 64,
        " ",
        "",
        None,
        42,
    ],
)
def test_validate_archetype_code_rejects_malformed_code_naming_archetype(
    code: object,
) -> None:
    with pytest.raises(TmfApiError) as exc_info:
        domain.validate_archetype_code(code)
    err = exc_info.value
    assert err.kind == TmfErrorKind.VALIDATION
    assert err.reason == "InvalidInput"
    assert "archetype" in (err.message or "")


def test_validate_declaration_rejects_malformed_archetype_code_naming_archetype() -> (
    None
):
    for code in (
        "Managed-Hardware-Service",
        "managed hardware",
        "1shared",
        "a" + "b" * 64,
    ):
        err = _declaration_error(
            code,
            _valid_declarations(),
            archetype_definition=_archetype_view(),
        )
        assert err.kind == TmfErrorKind.VALIDATION
        assert err.reason == "InvalidInput"
        assert "archetype" in (err.message or "")


# -- Rules 1-4 against parsed registry views --------------------------------


def test_valid_declaration_is_normalised_sorted_by_modifier_code() -> None:
    result = domain.validate_declaration(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_view(),
        modifier_definitions=_modifier_views(),
    )
    assert result == _normalised_valid_declarations()


def test_valid_declaration_accepts_parsed_models() -> None:
    models = [
        domain.ModifierDeclaration.model_validate(item)
        for item in _valid_declarations()
    ]
    result = domain.validate_declaration(
        "managed-hardware-service",
        models,
        archetype_definition=_archetype_view(),
        modifier_definitions=_modifier_views(),
    )
    assert result == _normalised_valid_declarations()


def test_unknown_archetype_is_rejected_with_exact_message() -> None:
    err = _declaration_error(
        "smart-toaster",
        _valid_declarations(),
        archetype_definition=None,
    )
    assert err.message == "Archetype 'smart-toaster' does not exist"


def test_retired_archetype_is_rejected_with_exact_message() -> None:
    err = _declaration_error(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_view(status="retired"),
    )
    assert err.message == "Archetype 'managed-hardware-service' is in state 'retired'"


def test_missing_applicable_modifier_is_rejected_with_exact_message() -> None:
    missing_install = [
        item for item in _valid_declarations() if item["modifier"] != "install"
    ]
    err = _declaration_error(
        "managed-hardware-service",
        missing_install,
        archetype_definition=_archetype_view(),
    )
    assert err.message == (
        "modifier 'install' is required by archetype 'managed-hardware-service'"
    )


def test_non_applicable_modifier_is_rejected_with_exact_message() -> None:
    declarations = [
        {"modifier": "equipmentOwnership", "value": "rental"},
        {"modifier": "billingModel", "value": "usage"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 10},
        {"modifier": "highAvailability", "value": "no"},
    ]
    view = _archetype_view(
        code="pure-service",
        applicable_modifiers=("billingModel", "quantitySeat", "highAvailability"),
    )
    err = _declaration_error(
        "pure-service",
        declarations,
        archetype_definition=view,
    )
    assert err.message == (
        "modifier 'equipmentOwnership' is not applicable to archetype 'pure-service'"
    )


def test_duplicate_modifier_is_rejected_naming_the_modifier() -> None:
    declarations = _valid_declarations() + [{"modifier": "install", "value": "pro"}]
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_view(),
    )
    assert err.message == "modifier 'install' is declared more than once"


def test_unknown_modifier_definition_is_rejected_naming_the_modifier() -> None:
    err = _declaration_error(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_view(),
        modifier_definitions=_modifier_views(include_install=False),
    )
    assert err.message == "Modifier 'install' does not exist"


def test_retired_modifier_definition_is_rejected_naming_modifier_and_state() -> None:
    err = _declaration_error(
        "managed-hardware-service",
        _valid_declarations(),
        archetype_definition=_archetype_view(),
        modifier_definitions=_modifier_views(install_status="retired"),
    )
    assert err.message == "Modifier 'install' is in state 'retired'"


def test_disallowed_enumerated_value_is_rejected_naming_modifier_and_value() -> None:
    declarations = _replace_declaration(
        _valid_declarations(),
        "install",
        {"modifier": "install", "value": "sneaky"},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_view(),
    )
    assert err.message == (
        "Modifier 'install' value 'sneaky' is not allowed; "
        "allowed: self, pro, takeover, none"
    )


def test_integer_modifier_declared_with_a_value_is_a_shape_mismatch() -> None:
    declarations = _replace_declaration(
        _valid_declarations(),
        "quantitySeat",
        {"modifier": "quantitySeat", "value": "5"},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_view(),
    )
    assert err.message == (
        "Modifier 'quantitySeat' must declare minimum and maximum (integer modifier)"
    )


def test_enumerated_modifier_declared_with_bounds_is_a_shape_mismatch() -> None:
    declarations = _replace_declaration(
        _valid_declarations(),
        "install",
        {"modifier": "install", "minimum": 1, "maximum": 2},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_view(),
    )
    assert (
        err.message == "Modifier 'install' must declare a value (enumerated modifier)"
    )


@pytest.mark.parametrize(
    ("minimum", "maximum"),
    [(1, 10001), (0, 50)],
)
def test_bounds_outside_the_modifier_definition_are_rejected(
    minimum: int, maximum: int
) -> None:
    declarations = _replace_declaration(
        _valid_declarations(),
        "quantitySeat",
        {"modifier": "quantitySeat", "minimum": minimum, "maximum": maximum},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_view(),
    )
    assert err.message == (
        f"Modifier 'quantitySeat' bounds minimum {minimum} maximum {maximum} "
        "are outside the definition bounds minimum 1 maximum 10000"
    )


def test_minimum_greater_than_maximum_is_rejected() -> None:
    declarations = _replace_declaration(
        _valid_declarations(),
        "quantitySeat",
        {"modifier": "quantitySeat", "minimum": 100, "maximum": 10},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_view(),
    )
    assert (
        err.message
        == "Modifier 'quantitySeat' bounds minimum 100 maximum 10 are invalid"
    )


def test_missing_quantity_bound_is_rejected_naming_the_modifier() -> None:
    declarations = _replace_declaration(
        _valid_declarations(),
        "quantitySeat",
        {"modifier": "quantitySeat", "minimum": 1},
    )
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_view(),
    )
    assert err.message == "Modifier 'quantitySeat' requires both minimum and maximum"


@pytest.mark.parametrize("modifiers", [None, []])
def test_missing_or_empty_modifiers_is_rejected_naming_modifiers(
    modifiers: list[dict[str, object]] | None,
) -> None:
    err = _declaration_error(
        "managed-hardware-service",
        modifiers,
        archetype_definition=_archetype_view(),
    )
    assert err.message == "modifiers must contain at least one declaration"


def test_more_than_twenty_declarations_is_rejected_naming_modifiers() -> None:
    declarations = _valid_declarations() + [
        {"modifier": f"extraModifier{i}", "value": "x"} for i in range(13)
    ]
    err = _declaration_error(
        "managed-hardware-service",
        declarations,
        archetype_definition=_archetype_view(),
    )
    assert err.message == "modifiers must contain at most 20 declarations"


def test_missing_archetype_is_rejected_naming_archetype() -> None:
    for archetype in (None, ""):
        err = _declaration_error(
            archetype,
            _valid_declarations(),
            archetype_definition=_archetype_view(),
        )
        assert err.message == "archetype is required"


# -- Normalisation and wholesale PATCH replacement --------------------------


def test_normalise_modifiers_sorts_and_projects_canonical_shape() -> None:
    models = [
        domain.ModifierDeclaration.model_validate(item)
        for item in reversed(_valid_declarations())
    ]
    assert domain.normalise_modifiers(models) == _normalised_valid_declarations()


def test_apply_declaration_patch_replaces_modifiers_wholesale_and_normalises() -> None:
    patch = [
        {"modifier": "install", "value": "pro"},
        {"modifier": "billingModel", "value": "usage"},
    ]
    archetype, modifiers = domain.apply_declaration_patch(
        stored_archetype="managed-hardware-service",
        stored_modifiers=_valid_declarations(),
        patch_archetype=None,
        patch_modifiers=patch,
    )
    assert archetype == "managed-hardware-service"
    assert [item.modifier for item in modifiers] == ["billingModel", "install"]
    assert modifiers[0].value == "usage"
    assert modifiers[1].value == "pro"


def test_apply_declaration_patch_keeps_stored_values_when_patch_omits_them() -> None:
    stored_models = [
        domain.ModifierDeclaration.model_validate(item)
        for item in _valid_declarations()
    ]
    archetype, modifiers = domain.apply_declaration_patch(
        stored_archetype="managed-hardware-service",
        stored_modifiers=stored_models,
        patch_archetype="pure-service",
    )
    assert archetype == "pure-service"
    assert [item.modifier for item in modifiers] == sorted(_ALL_EIGHT_MODIFIERS)
