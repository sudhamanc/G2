"""Unit tests for galaxy_common.reference_data (task 1.1).

Covers the pinned cases of the task's verify line: case variants
(``GENERIC``, ``n/a``), the threat-model **F-1** cases (fullwidth
``Ｕｎｋｎｏｗｎ``, ``Gen\\u200beric``, padded ``" Generic "``), the env
override adding/removing tokens **per call** with fallback to the constant,
and every :func:`next_status` case including the reactivation refusal.
"""

from __future__ import annotations

import pytest

from galaxy_common.reference_data import (
    REFERENCE_STATUS_TRANSITIONS,
    RESERVED_CATCHALL_TOKENS,
    RESERVED_TOKENS_ENV_VAR,
    assert_entry_values_ok,
    assert_value_ok,
    next_status,
    reserved_tokens,
)
from galaxy_common.tmf import TmfApiError, TmfErrorKind

# --------------------------------------------------------------------------
# The default reserved list
# --------------------------------------------------------------------------


def test_default_list_is_the_frozen_casefolded_constant() -> None:
    assert RESERVED_CATCHALL_TOKENS == frozenset(
        {
            "generic",
            "unknown",
            "n/a",
            "none",
            "other",
            "misc",
            "tbd",
            "various",
            "multiple",
            "all",
            "default",
        }
    )
    assert reserved_tokens() == RESERVED_CATCHALL_TOKENS


# --------------------------------------------------------------------------
# Catch-all rejection — case variants and the F-1 normalization cases
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "Generic",
        "GENERIC",
        "gEnErIc",
        "Unknown",
        "UNKNOWN",
        "n/a",
        "N/A",
        "None",
        "Other",
        "Misc",
        "TBD",
        "Various",
        "Multiple",
        "All",
        "Default",
    ],
)
def test_case_variants_of_every_reserved_token_are_rejected(value: str) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        assert_entry_values_ok("ACME-FIBER", value)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert value in (excinfo.value.message or "")
    assert "name" in (excinfo.value.message or "")


@pytest.mark.parametrize(
    "value",
    [
        "Generic",
        "GENERIC",
        "Unknown",
        "n/a",
        "Misc",
        "TBD",
    ],
)
def test_reserved_code_is_rejected_naming_the_field(value: str) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        assert_entry_values_ok(value, "Acme Fiber Co")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert value in (excinfo.value.message or "")
    assert "code" in (excinfo.value.message or "")


@pytest.mark.parametrize(
    "value",
    [
        "Ｕｎｋｎｏｗｎ",  # fullwidth (F-1: NFKC → Unknown)
        "ＧＥＮＥＲＩＣ",  # fullwidth (F-1: NFKC → GENERIC)
        "Gen\u200beric",  # zero-width space inside (F-1: Cf strip)
        "\u200bGeneric",  # leading zero-width space
        "Generic\u200b",  # trailing zero-width space
        "Generic\u00ad",  # soft hyphen (Cf)
        "Generic\u202e",  # bidi control (Cf)
        " Generic ",  # padded (F-1: trim)
        "\tGeneric\n",  # padded with control whitespace
        "ｎ／ａ",  # fullwidth n/a (F-1: NFKC → n/a)
    ],
)
def test_f1_unicode_and_padding_variants_are_rejected(value: str) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        assert_entry_values_ok("SITE_ACCESS_DENIED", value)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    # The message names the offending value verbatim (the caller's input).
    assert value in (excinfo.value.message or "")


def test_code_is_checked_before_name() -> None:
    # The pinned create order validates code then name: a payload that is
    # reserved in BOTH fields is reported against `code` first.
    with pytest.raises(TmfApiError) as excinfo:
        assert_entry_values_ok("Generic", "Misc")
    assert "code" in (excinfo.value.message or "")


def test_field_level_check_is_the_patch_path_rule() -> None:
    # The patch path checks the new `name` alone (code is immutable); the
    # field-level helper is the same rule, same normalization.
    assert_value_ok("name", "Acme Fiber Co")
    with pytest.raises(TmfApiError) as excinfo:
        assert_value_ok("name", "ＭＩＳＣ")  # fullwidth (F-1)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert "name" in (excinfo.value.message or "")


@pytest.mark.parametrize(
    "value",
    [
        "SITE_ACCESS_DENIED",
        "ACME-FIBER",
        "M-42",
        "UNDERLAY_SLIP",
        "Acme Fiber Co",
        "TBA",  # a near-synonym outside the list — accepted risk R-1
        "Genericness",  # a superstring of a token is NOT a token
        "The Generic One",
        "ＡＣＭＥ",  # fullwidth non-reserved value: stored untouched
    ],
)
def test_non_reserved_values_pass(value: str) -> None:
    assert_entry_values_ok(value, "Acme Fiber Co")


def test_comparison_does_not_touch_stored_values() -> None:
    # The F-1 normalization is comparison-only: a padded-but-legal value is
    # accepted verbatim (the handler stores the input as given — case-sensitive
    # uniqueness is unaffected).
    assert_entry_values_ok(" ACME ", "  Acme Fiber  ")


# --------------------------------------------------------------------------
# The env override — read per call, malformed entries ignored, fallback
# --------------------------------------------------------------------------


def test_env_override_adds_and_removes_tokens_per_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unset → the constant.
    monkeypatch.delenv(RESERVED_TOKENS_ENV_VAR, raising=False)
    assert reserved_tokens() == RESERVED_CATCHALL_TOKENS

    # The override REPLACES the list: "tba" is added, "generic" removed.
    monkeypatch.setenv(RESERVED_TOKENS_ENV_VAR, "TBA, Placeholder")
    tokens = reserved_tokens()
    assert tokens == frozenset({"tba", "placeholder"})
    with pytest.raises(TmfApiError):  # "tba" is now reserved
        assert_entry_values_ok("ACME", "Tba")
    with pytest.raises(TmfApiError):
        assert_entry_values_ok("ACME", "Placeholder")
    # "generic" is no longer reserved under the override.
    assert_entry_values_ok("ACME", "Generic")

    # Read on EVERY call — no module reload needed.
    monkeypatch.setenv(RESERVED_TOKENS_ENV_VAR, "tba")
    assert reserved_tokens() == frozenset({"tba"})
    with pytest.raises(TmfApiError):
        assert_entry_values_ok("ACME", "TBA")
    assert_entry_values_ok("ACME", "Placeholder")  # removed again


@pytest.mark.parametrize("raw", ["", "   ", ",,,", " , , "])
def test_unset_or_all_malformed_override_falls_back_to_the_constant(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    monkeypatch.setenv(RESERVED_TOKENS_ENV_VAR, raw)
    assert reserved_tokens() == RESERVED_CATCHALL_TOKENS


def test_malformed_entries_are_ignored_not_fatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(RESERVED_TOKENS_ENV_VAR, "tba,,, ,\u200b,")
    assert reserved_tokens() == frozenset({"tba"})


def test_override_tokens_are_normalized_like_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A fullwidth / zero-width-padded override token matches the same
    # normalized inputs (F-1 applies to the list itself too).
    monkeypatch.setenv(RESERVED_TOKENS_ENV_VAR, " ＴＢＡ , Gen\u200beric ")
    assert reserved_tokens() == frozenset({"tba", "generic"})
    with pytest.raises(TmfApiError):
        assert_entry_values_ok("ACME", "ＴＢＡ")
    with pytest.raises(TmfApiError):
        assert_entry_values_ok("ACME", "GENERIC")


# --------------------------------------------------------------------------
# The state machine — every case incl. the reactivation refusal
# --------------------------------------------------------------------------


def test_transitions_table_has_no_path_back() -> None:
    assert REFERENCE_STATUS_TRANSITIONS["active"] == frozenset({"retired"})
    assert REFERENCE_STATUS_TRANSITIONS["retired"] == frozenset()


def test_active_to_retired_is_the_only_transition() -> None:
    assert next_status("active", "retired") == "retired"


@pytest.mark.parametrize("status", ["active", "retired"])
def test_same_status_is_a_no_op(status: str) -> None:
    # Idempotent re-application: 200, no event (m-1582 (3)).
    assert next_status(status, status) == status


def test_reactivation_is_refused_with_a_state_conflict() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        next_status("retired", "active")
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
    assert excinfo.value.reason == "StateConflict"


@pytest.mark.parametrize(
    ("current", "requested"),
    [
        ("draft", "retired"),  # unknown current status
        ("active", "draft"),  # unknown requested status
        ("active", "archived"),
    ],
)
def test_unknown_statuses_are_validation_errors(current: str, requested: str) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        next_status(current, requested)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
