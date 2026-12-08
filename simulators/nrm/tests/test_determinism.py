"""Unit tests for the seeded-RNG derivation and deterministic charge ids
(task 7.1) — "Seeded replay is deterministic": the same seed + scenario
replays the same outcome pattern."""

from __future__ import annotations

from nrm_simulator import domain


def test_deterministic_charge_id_is_stable() -> None:
    first = domain.deterministic_charge_id(
        seed="demo-seed-1", order_item_ref="oi-9", kind="charge-start"
    )
    second = domain.deterministic_charge_id(
        seed="demo-seed-1", order_item_ref="oi-9", kind="charge-start"
    )
    assert first == second
    assert first.startswith("ch-")
    assert len(first) == 15  # "ch-" + 12 hex chars
    # A different seed / order item / kind → a different id.
    assert (
        domain.deterministic_charge_id(
            seed="other", order_item_ref="oi-9", kind="charge-start"
        )
        != first
    )
    assert (
        domain.deterministic_charge_id(
            seed="demo-seed-1", order_item_ref="oi-10", kind="charge-start"
        )
        != first
    )
    assert (
        domain.deterministic_charge_id(
            seed="demo-seed-1", order_item_ref="oi-9", kind="charge-stop"
        )
        != first
    )


def test_seeded_rng_is_reproducible() -> None:
    a = domain.derive_rng("seed-1", "happy", 3, 1)
    b = domain.derive_rng("seed-1", "happy", 3, 1)
    c = domain.derive_rng("seed-1", "happy", 4, 1)  # a different counter
    assert [a.random() for _ in range(5)] == [b.random() for _ in range(5)]
    assert [a.random() for _ in range(5)] != [c.random() for _ in range(5)]


def test_injection_is_deterministic_per_seed_scenario() -> None:
    """The same seed + scenario + counter + attempt → the same injection."""
    rng_a = domain.derive_rng("demo-seed-1", "happy", 7, 1)
    rng_b = domain.derive_rng("demo-seed-1", "happy", 7, 1)
    inj_a = domain.resolve_injection(rng_a, latency_ms=250, failure_rate=10.0)
    inj_b = domain.resolve_injection(rng_b, latency_ms=250, failure_rate=10.0)
    assert inj_a == inj_b


def test_scenario_catalogue_has_the_five_scenarios() -> None:
    catalogue = domain.scenario_catalogue()
    assert [info.name for info in catalogue] == list(domain.SCENARIOS)
    assert set(domain.SCENARIOS) == {
        "happy",
        "slow",
        "reject-charge-start",
        "late-confirmation",
        "down",
    }
    for info in catalogue:
        assert info.description


def test_late_confirmation_delay_fits_the_invocation_budget() -> None:
    """CR-SIM-02: the late-confirmation callback delay must stay BELOW the
    simulator function's timeout (300 s — infra/lib/nrm-simulator-stack.ts),
    or the sleep inside the invocation is killed before the signed callback
    fires (the old 300000 ms default never delivered); and ABOVE the
    platform's 120 s confirmation deadline, so the polling fallback
    retrieves the confirmation first and the late callback races it (the
    scenario's point)."""
    from nrm_simulator.seed import SCENARIO_DEFAULTS

    delay_ms = SCENARIO_DEFAULTS["late-confirmation"]["callbackDelayMs"]
    function_timeout_ms = 300_000  # infra/lib/nrm-simulator-stack.ts (300 s)
    platform_deadline_ms = 120_000  # the billing-bridge confirmation deadline
    assert platform_deadline_ms < delay_ms < function_timeout_ms
