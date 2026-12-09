"""Unit tests for ``domain.py`` (task 3.1).

Every diff branch, every resolution outcome, the interaction-type validation
and each error-mapping row (design §12).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from party_account import domain

# --------------------------------------------------------------------------
# Party-role diff (design §3) — every branch
# --------------------------------------------------------------------------


def test_diff_not_projected_is_insert() -> None:
    diff = domain.diff_party_role(None, {"email": "a@b.c"})
    assert diff.action == "insert"
    assert diff.changed_characteristics == []


def test_diff_projected_unchanged_is_touch_no_event() -> None:
    existing = {"attributes": {"email": "a@b.c", "phone": "555"}}
    diff = domain.diff_party_role(existing, {"email": "a@b.c", "phone": "555"})
    assert diff.action == "touch"
    assert diff.changed_characteristics == []


def test_diff_projected_attributes_differ_is_update_with_changed() -> None:
    existing = {"attributes": {"email": "old@x.test", "phone": "555"}}
    diff = domain.diff_party_role(existing, {"email": "new@x.test", "phone": "555"})
    assert diff.action == "update"
    # Only the changed characteristic is carried.
    assert diff.changed_characteristics == [
        {"@type": "StringCharacteristic", "name": "email", "value": "new@x.test"}
    ]


def test_diff_added_attribute_is_a_change() -> None:
    existing = {"attributes": {"email": "a@b.c"}}
    diff = domain.diff_party_role(existing, {"email": "a@b.c", "phone": "555"})
    assert diff.action == "update"
    assert diff.changed_characteristics == [
        {"@type": "StringCharacteristic", "name": "phone", "value": "555"}
    ]


def test_diff_missing_attributes_column_treated_as_empty() -> None:
    diff = domain.diff_party_role({"attributes": None}, {"email": "a@b.c"})
    assert diff.action == "update"
    assert len(diff.changed_characteristics) == 1


def test_changed_characteristics_types() -> None:
    changed = domain.changed_characteristics(
        {}, {"s": "x", "i": 1, "f": 1.5, "b": True}
    )
    by_name = {entry["name"]: entry["@type"] for entry in changed}
    assert by_name == {
        "s": "StringCharacteristic",
        "i": "IntegerCharacteristic",
        "f": "DecimalCharacteristic",
        "b": "BooleanCharacteristic",
    }


def test_characteristic_entries_full_map() -> None:
    entries = domain.characteristic_entries({"email": "a@b.c"})
    assert entries == [
        {"@type": "StringCharacteristic", "name": "email", "value": "a@b.c"}
    ]


# --------------------------------------------------------------------------
# Resolution matching (design §4) — every outcome
# --------------------------------------------------------------------------


def _role_row(external_id: str, system: str = "party-simulator") -> dict[str, object]:
    return {
        "id": f"r-id-{external_id}-{system}",
        "external_id": external_id,
        "system_of_record": system,
        "name": f"role-{external_id}",
        "last_synced_at": datetime(2026, 12, 6, tzinfo=UTC),
    }


def test_match_exactly_one_resolves_with_system_of_record_and_timestamp() -> None:
    outcome = domain.match_reference(
        "ext-party-3", [_role_row("ext-party-3")], reference_type="PartyRole"
    )
    assert "reason" not in outcome
    resolved = outcome["resolved"]
    assert resolved["@type"] == "PartyRole"
    assert resolved["externalId"] == "ext-party-3"
    assert resolved["systemOfRecord"] == "party-simulator"
    assert resolved["name"] == "role-ext-party-3"
    assert resolved["lastSyncedAt"] == "2026-12-06T00:00:00+00:00"


def test_match_none_is_not_found() -> None:
    outcome = domain.match_reference("ba-999", [], reference_type="Account")
    assert outcome == {"reason": "notFound"}


def test_match_out_of_scope_is_not_found_indistinguishable() -> None:
    """A match outside a PM's assigned scope never reaches the matcher (the
    row-filtered query does not return it) — so it is reported notFound,
    indistinguishable from a genuinely unknown id (TM-PA-02)."""
    outcome = domain.match_reference("r-a", [], reference_type="PartyRole")
    assert outcome == {"reason": "notFound"}


def test_match_more_than_one_is_ambiguous() -> None:
    outcome = domain.match_reference(
        "ext-party-3",
        [_role_row("ext-party-3", "system-a"), _role_row("ext-party-3", "system-b")],
        reference_type="PartyRole",
    )
    assert outcome == {"reason": "ambiguous"}


def test_match_resolved_last_synced_none_is_omitted() -> None:
    """test-1: a resolved reference without a last-synced timestamp omits
    ``lastSyncedAt`` — the contract declares it a non-nullable string, so a
    null would violate the schema (the platform exclude_none convention)."""
    row = _role_row("ext-party-3")
    row["last_synced_at"] = None
    outcome = domain.match_reference("ext-party-3", [row], reference_type="PartyRole")
    assert "lastSyncedAt" not in outcome["resolved"]


# --------------------------------------------------------------------------
# Interaction type validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize("interaction_type", domain.INTERACTION_TYPES)
def test_validate_interaction_type_accepts_every_enum_value(
    interaction_type: str,
) -> None:
    assert domain.validate_interaction_type(interaction_type) == interaction_type


def test_validate_interaction_type_rejects_unknown() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_interaction_type("sms")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert "sms" in (excinfo.value.message or "")


def test_validate_interaction_type_rejects_missing() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_interaction_type(None)
    assert excinfo.value.kind == TmfErrorKind.VALIDATION


# --------------------------------------------------------------------------
# TMF error-mapping rules (design §12) — each row
# --------------------------------------------------------------------------


def test_invalid_input_names_the_offender() -> None:
    exc = domain.invalid_input("relatedParty[1].externalId is required")
    assert exc.kind == TmfErrorKind.VALIDATION
    assert exc.reason == "InvalidInput"
    assert "relatedParty[1]" in (exc.message or "")


def test_missing_idempotency_key() -> None:
    exc = domain.missing_idempotency_key()
    assert exc.kind == TmfErrorKind.VALIDATION
    assert exc.reason == "MissingIdempotencyKey"


def test_not_found_names_the_id() -> None:
    exc = domain.not_found("customer", "ext-cust-9")
    assert exc.kind == TmfErrorKind.NOT_FOUND
    assert exc.reason == "NotFound"
    assert "ext-cust-9" in (exc.message or "")


def test_forbidden() -> None:
    exc = domain.forbidden()
    assert exc.kind == TmfErrorKind.AUTHORIZATION
    assert exc.reason == "Forbidden"


def test_policy_unavailable() -> None:
    exc = domain.policy_unavailable()
    assert exc.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"


def test_source_unavailable() -> None:
    exc = domain.source_unavailable()
    assert exc.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "SourceOfTruthUnavailable"


def test_service_unavailable() -> None:
    exc = domain.service_unavailable()
    assert exc.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "ServiceUnavailable"


def test_command_in_progress() -> None:
    exc = domain.command_in_progress()
    assert exc.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "CommandInProgress"
