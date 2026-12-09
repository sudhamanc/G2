"""Task 3.1: durations, models and the canonical hash."""

from __future__ import annotations

import copy
import random
from typing import Any

import pytest
from helpers import act1, call, doc
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from galaxy_fulfillment_dsl.canonical import canonical_document, canonical_json
from galaxy_fulfillment_dsl.durations import (
    InvalidDurationError,
    format_seconds,
    normalize_duration,
    parse_duration,
)
from galaxy_fulfillment_dsl.models import FulfillmentPattern

# -- durations -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("PT90S", "PT1M30S"),
        ("PT24H", "P1D"),
        ("P1DT0H", "P1D"),
        ("PT60M", "PT1H"),
        ("P365D", "P365D"),
        ("PT1S", "PT1S"),
        ("P1DT2H3M4S", "P1DT2H3M4S"),
    ],
)
def test_duration_normalization(raw: str, normalized: str) -> None:
    assert normalize_duration(raw) == normalized
    assert parse_duration(normalized) == parse_duration(raw)


@pytest.mark.parametrize(
    "bad",
    [
        "PT0S",
        "P0D",
        "P366D",
        "PT8761H",
        "P1Y",
        "P1M",
        "P1W",
        "PT",
        "P",
        "1D",
        "",
        "p1d",
        "PT-1S",
        None,
        5,
    ],
)
def test_duration_rejections(bad: Any) -> None:
    with pytest.raises(InvalidDurationError):
        parse_duration(bad)


def test_format_seconds_rejects_non_positive() -> None:
    with pytest.raises(InvalidDurationError):
        format_seconds(0)


@given(st.integers(min_value=1, max_value=365 * 86_400))
def test_duration_roundtrip_property(total: int) -> None:
    assert parse_duration(format_seconds(total)) == total


# -- models: closure and strictness ------------------------------------------------


def test_models_are_closed_and_strict() -> None:
    FulfillmentPattern.model_validate(doc(call()))
    with pytest.raises(ValidationError):
        FulfillmentPattern.model_validate(doc({**call(), "surprise": 1}))
    with pytest.raises(ValidationError):
        FulfillmentPattern.model_validate(doc({**call(), "ponr": "true"}))
    with pytest.raises(ValidationError):
        FulfillmentPattern.model_validate({**doc(call()), "extra": 1})
    with pytest.raises(ValidationError):
        FulfillmentPattern.model_validate(doc({**call(), "kind": "nope"}))


# -- canonical hash ---------------------------------------------------------------------


def test_canonical_is_sorted_materialized_and_normalized() -> None:
    step = call("b", timeout="PT24H")
    del step["dependsOn"], step["ponr"]
    step["retryPolicy"] = {
        **step["retryPolicy"],
        "backoffCoefficient": 2.0,
        "nonRetryableErrors": [],
    }
    canonical, digest = canonical_document(doc(step, call("a")))
    assert [s["id"] for s in canonical["steps"]] == ["a", "b"]
    b = canonical["steps"][1]
    assert b["dependsOn"] == [] and b["ponr"] is False and b["timeout"] == "P1D"
    assert b["retryPolicy"]["backoffCoefficient"] == 2
    assert isinstance(b["retryPolicy"]["backoffCoefficient"], int)
    assert "nonRetryableErrors" not in b["retryPolicy"] and "jeopardyAfter" not in b
    assert len(digest) == 64
    assert canonical_json(canonical) == canonical_json(canonical_document(canonical)[0])
    text = canonical_json(canonical)
    assert (
        ": " not in text and ", " not in text and text.startswith('{"dslVersion":"1.0"')
    )


def test_canonical_is_idempotent_and_ignores_read_only_compensated_by() -> None:
    canonical, digest = canonical_document(act1())
    again, digest2 = canonical_document(canonical)
    assert (again, digest2) == (canonical, digest)
    with_ro = act1()
    with_ro["steps"][0]["compensatedBy"] = "cancel-design"
    assert canonical_document(with_ro)[1] == digest


def test_equivalent_durations_hash_equal() -> None:
    a = act1()
    b = copy.deepcopy(a)
    b["steps"][0]["timeout"] = "PT48H"  # == P2D
    assert canonical_document(a)[1] == canonical_document(b)[1]


def _shuffled(document: dict[str, Any], seed: int) -> dict[str, Any]:
    rng = random.Random(seed)
    out = copy.deepcopy(document)
    rng.shuffle(out["steps"])
    for i, step in enumerate(out["steps"]):
        items = list(step.items())
        rng.shuffle(items)
        out["steps"][i] = dict(items)
        for key in ("dependsOn", "repeats"):
            if key in step:
                rng.shuffle(step[key])
    return out


@given(st.integers(min_value=0, max_value=10_000))
def test_shuffling_never_changes_the_hash(seed: int) -> None:
    base = act1()
    assert canonical_document(_shuffled(base, seed))[1] == canonical_document(base)[1]


@pytest.mark.parametrize(
    "edit",
    [
        lambda d: d["steps"][0].__setitem__("operation", "other"),
        lambda d: d["steps"][0].__setitem__("timeout", "P3D"),
        lambda d: d["steps"][0].__setitem__("ponr", True),
        lambda d: d["steps"][0]["retryPolicy"].__setitem__("maxAttempts", 4),
        lambda d: d["steps"][0]["dependsOn"].append("notify"),
        lambda d: d["steps"].pop(),
        lambda d: d["steps"][0].__setitem__("name", "renamed"),
    ],
)
def test_any_semantic_edit_changes_the_hash(edit: Any) -> None:
    base = act1()
    edited = act1()
    edit(edited)
    assert canonical_document(edited)[1] != canonical_document(base)[1]


def test_hash_is_stable_golden() -> None:
    assert canonical_document(act1())[1] == canonical_document(act1())[1]
    assert canonical_document(act1())[1] == (
        "b18ab41fd6d6d2b67ef6af7c42a05206f8319da0325c9b991c7033a8255856a2"
    )
