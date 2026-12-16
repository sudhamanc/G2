"""Task 3.1 — the deterministic derivation and ids (design §3, §6)."""

from __future__ import annotations

import hashlib
from pathlib import Path

from fulfillment_core.rng import frac, rejection_record_id, work_id

# -- the derivation, pinned against a hand-computed value ---------------------

HAND_COMPUTED = hashlib.sha256(b"a|b|c").hexdigest()[:16]


def test_frac_matches_the_hand_computed_derivation() -> None:
    assert frac("a", "b", "c") == int(HAND_COMPUTED, 16) / 16**16


def test_frac_is_deterministic_across_calls() -> None:
    assert frac("demo-seed-1", "partial-failure", "partial", "site-a") == frac(
        "demo-seed-1", "partial-failure", "partial", "site-a"
    )


def test_frac_in_unit_interval() -> None:
    for i in range(50):
        value = frac("x", i)
        assert 0.0 <= value < 1.0


# -- the design's pinned demo-seed-1 partial-failure fracs ---------------------


def test_pinned_partial_failure_fracs() -> None:
    # design §3: site-a 0.9856 => completed, site-b 0.8288 => completed,
    # site-c 0.0371 => failed (threshold 0.5).
    assert (
        round(frac("demo-seed-1", "partial-failure", "partial", "site-a"), 4) == 0.9856
    )
    assert (
        round(frac("demo-seed-1", "partial-failure", "partial", "site-b"), 4) == 0.8288
    )
    assert (
        round(frac("demo-seed-1", "partial-failure", "partial", "site-c"), 4) == 0.0371
    )


# -- the pinned failureRate example --------------------------------------------


def test_pinned_failure_rate_example() -> None:
    # design §3 (seed demo-seed-1, scenario partial-failure, rate 50):
    # counters 1-6 => reject, pass, reject, pass, pass, reject.
    from fulfillment_core.scenario import failure_rate_hit

    got = [
        failure_rate_hit("demo-seed-1", "partial-failure", c, 50) for c in range(1, 7)
    ]
    assert got == [True, False, True, False, False, True]


# -- the deterministic ids -------------------------------------------------------


def test_work_id_is_deterministic_and_key_sensitive() -> None:
    a = work_id(
        "wo-", "demo-seed-1", "oi-1", "site-a", "ott-security-activation", "key-1"
    )
    b = work_id(
        "wo-", "demo-seed-1", "oi-1", "site-a", "ott-security-activation", "key-1"
    )
    c = work_id(
        "wo-", "demo-seed-1", "oi-1", "site-a", "ott-security-activation", "key-2"
    )
    assert a == b  # same key + refs => same id (idempotent replay is consistent)
    assert a != c  # distinct keys => distinct work
    assert a.startswith("wo-") and len(a) == 15  # prefix + 12 hex


def test_rejection_record_id_is_deterministic() -> None:
    a = rejection_record_id("demo-seed-1", "happy-path", "key-1", 3)
    b = rejection_record_id("demo-seed-1", "happy-path", "key-1", 3)
    c = rejection_record_id("demo-seed-1", "happy-path", "key-1", 4)
    assert a == b and a != c
    assert a.startswith("rej-") and len(a) == 16


# -- the no-random-module guard (design §3) --------------------------------------


def test_no_random_module_in_the_package() -> None:
    src_dir = Path(__file__).resolve().parents[1] / "src" / "fulfillment_core"
    offenders = [
        path.name
        for path in src_dir.glob("*.py")
        if "import random" in path.read_text() or "from random" in path.read_text()
    ]
    assert offenders == []
