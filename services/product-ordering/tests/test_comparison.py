"""Unit tests for the shared comparison primitives (RC-IA-5 / RC-IA-3).

The single implementation behind both the routing predicate library and the
contracted-value validation. The aware/naive matrix pins RC-IA-3's fail-closed
contract: an offset-aware vs offset-naive date-time pair is incomparable
(``compare`` → None, ``equals`` → False) and never raises ``TypeError``.
"""

from __future__ import annotations

import pytest

from product_ordering import comparison

# An offset-aware and an offset-naive ISO 8601 date-time for the same wall
# clock — the mixed-awareness pair that used to raise TypeError.
AWARE = "2027-06-15T00:00:00Z"
NAIVE = "2027-06-15T00:00:00"
AWARE_LATER = "2027-06-30T00:00:00Z"
NAIVE_LATER = "2027-06-30T00:00:00"


# --------------------------------------------------------------------------
# compare — ordering
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        # Numbers.
        (1, 2, -1),
        (2, 1, 1),
        (2, 2, 0),
        (1.5, 2, -1),
        # Aware vs aware — comparable.
        ("2027-06-15T00:00:00Z", "2027-06-30T00:00:00Z", -1),
        ("2027-06-30T00:00:00Z", "2027-06-15T00:00:00Z", 1),
        # Naive vs naive — comparable.
        ("2027-06-15T00:00:00", "2027-06-30T00:00:00", -1),
        # RC-IA-3: awareness mismatch — incomparable, never a TypeError.
        (AWARE, NAIVE, None),
        (NAIVE, AWARE, None),
        (AWARE, NAIVE_LATER, None),
        (NAIVE_LATER, AWARE, None),
        # Mixed number vs date-time string — incomparable.
        (5, AWARE, None),
        # Non-date-time strings — incomparable for ordering.
        ("abc", "def", None),
    ],
)
def test_compare(left: object, right: object, expected: int | None) -> None:
    assert comparison.compare(left, right) == expected


def test_compare_never_raises_on_mixed_awareness() -> None:
    """The RC-IA-3 repro: the exact pair that raised TypeError now returns
    None (incomparable) instead of crashing."""
    # Both parse as datetimes; one aware, one naive.
    assert comparison.compare(AWARE, NAIVE) is None
    assert comparison.compare(NAIVE, AWARE) is None


# --------------------------------------------------------------------------
# equals — type-aware equality
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        # Booleans never equal numbers.
        (True, 1, False),
        (False, 0, False),
        (True, True, True),
        # Numbers.
        (1, 1, True),
        (1, 2, False),
        (1, 1.0, True),
        # Aware vs aware — compare by instant.
        ("2027-06-15T00:00:00Z", "2027-06-15T00:00:00Z", True),
        ("2027-06-15T00:00:00Z", "2027-06-30T00:00:00Z", False),
        # Naive vs naive.
        ("2027-06-15T00:00:00", "2027-06-15T00:00:00", True),
        # RC-IA-3: awareness mismatch — not equal (fail closed).
        (AWARE, NAIVE, False),
        (NAIVE, AWARE, False),
        # Same wall clock, different offsets that are both aware — equal
        # instants compare equal (both aware, so comparable).
        ("2027-06-15T00:00:00Z", "2027-06-15T02:00:00+02:00", True),
        # Plain strings (not dates) — equality.
        ("abc", "abc", True),
        ("abc", "def", False),
        # Non-(bool/number/str-str) pairs — not equal (fail closed).
        (None, None, False),
    ],
)
def test_equals(left: object, right: object, expected: bool) -> None:
    assert comparison.equals(left, right) is expected


def test_equals_never_raises_on_mixed_awareness() -> None:
    assert comparison.equals(AWARE, NAIVE) is False
    assert comparison.equals(NAIVE, AWARE) is False


# --------------------------------------------------------------------------
# is_number / as_datetime
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [(1, True), (1.5, True), (True, False), ("1", False), (None, False)],
)
def test_is_number(value: object, expected: bool) -> None:
    assert comparison.is_number(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2027-06-15T00:00:00Z", True),
        ("2027-06-15T00:00:00", True),
        ("2027-06-15T00:00:00+02:00", True),
        ("not-a-date", False),
        ("", False),
        (5, False),
        (None, False),
    ],
)
def test_as_datetime(value: object, expected: bool) -> None:
    assert (comparison.as_datetime(value) is not None) is expected
