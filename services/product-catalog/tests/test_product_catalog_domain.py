"""Unit tests for the pure domain logic (tasks 3.1–3.3).

No I/O, no AWS — the lifecycle state machine, versioning/slug derivation,
characteristic + service-link validation and the merge-patch allowlist.
"""

from __future__ import annotations

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from product_catalog import domain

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
        domain.validate_characteristics(["not-an-object"])  # type: ignore[list-item]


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
        domain.validate_service_links(["not-an-object"])  # type: ignore[list-item]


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
