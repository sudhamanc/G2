"""Unit tests for the simulator's determinism (task 7.1): the seeded-RNG
derivation and the deterministic item-id derivation — the spec scenario "Same
seed replays identically" (same seed + scenario → identical outcome pattern).
"""

from __future__ import annotations

from inventory_simulator import domain

# --------------------------------------------------------------------------
# Seeded-RNG derivation
# --------------------------------------------------------------------------


def test_same_inputs_produce_the_same_sequence() -> None:
    """The same seed + scenario + counter + attempt → the same outcome
    pattern (the spec's "same seed replays identically")."""
    first = domain.derive_rng("demo-seed-1", "happy-path", 3, 1)
    second = domain.derive_rng("demo-seed-1", "happy-path", 3, 1)
    assert [first.random() for _ in range(5)] == [second.random() for _ in range(5)]


def test_different_inputs_diverge() -> None:
    base = domain.derive_rng("seed-a", "happy-path", 1, 1)
    other_seed = domain.derive_rng("seed-b", "happy-path", 1, 1)
    other_scenario = domain.derive_rng("seed-a", "reject", 1, 1)
    other_counter = domain.derive_rng("seed-a", "happy-path", 2, 1)
    other_attempt = domain.derive_rng("seed-a", "happy-path", 1, 2)
    draws = [base.random() for _ in range(3)]
    assert [other_seed.random() for _ in range(3)] != draws
    assert [other_scenario.random() for _ in range(3)] != draws
    assert [other_counter.random() for _ in range(3)] != draws
    assert [other_attempt.random() for _ in range(3)] != draws


def test_injection_is_deterministic_per_derivation() -> None:
    """The injected latency/failure decision is a pure function of the
    derivation — the replay pattern is identical."""
    outcomes = []
    for _ in range(2):
        rng = domain.derive_rng("demo-seed-1", "timeout", 7, 2)
        outcomes.append(domain.resolve_injection(rng, latency_ms=50, failure_rate=0.3))
    assert outcomes[0] == outcomes[1]


def test_injection_failure_rate_zero_never_fails() -> None:
    rng = domain.derive_rng("seed", "happy-path", 1, 1)
    for _ in range(10):
        injection = domain.resolve_injection(rng, latency_ms=100, failure_rate=0.0)
        assert not injection.fails


def test_injection_latency_jitter_within_bounds() -> None:
    rng = domain.derive_rng("seed", "happy-path", 1, 1)
    for _ in range(20):
        injection = domain.resolve_injection(rng, latency_ms=100, failure_rate=0.0)
        assert 75 <= injection.latency_ms <= 125


# --------------------------------------------------------------------------
# Deterministic item-id derivation
# --------------------------------------------------------------------------


def test_item_id_is_deterministic() -> None:
    first = domain.deterministic_item_id(
        seed="demo-seed-1",
        inventory_type="product",
        order_id="order-1",
        order_item_id="1",
        site_id="site-a",
    )
    second = domain.deterministic_item_id(
        seed="demo-seed-1",
        inventory_type="product",
        order_id="order-1",
        order_item_id="1",
        site_id="site-a",
    )
    assert first == second
    assert first.startswith("inv-")
    assert len(first) == len("inv-") + 12


def test_item_id_varies_per_grain_member() -> None:
    base = domain.deterministic_item_id(
        seed="s",
        inventory_type="product",
        order_id="o",
        order_item_id="1",
        site_id="site",
    )
    assert (
        domain.deterministic_item_id(
            seed="s2",
            inventory_type="product",
            order_id="o",
            order_item_id="1",
            site_id="site",
        )
        != base
    )
    assert (
        domain.deterministic_item_id(
            seed="s",
            inventory_type="service",
            order_id="o",
            order_item_id="1",
            site_id="site",
        )
        != base
    )
    assert (
        domain.deterministic_item_id(
            seed="s",
            inventory_type="product",
            order_id="o",
            order_item_id="2",
            site_id="site",
        )
        != base
    )
    assert (
        domain.deterministic_item_id(
            seed="s",
            inventory_type="product",
            order_id="o",
            order_item_id="1",
            site_id="site2",
        )
        != base
    )


# --------------------------------------------------------------------------
# Body parsing (action + order item reference + site)
# --------------------------------------------------------------------------


def test_parse_product_body() -> None:
    parsed = domain.parse_product_body(
        {
            "@type": "Product",
            "status": "active",
            "productOrderItem": [{"id": "1"}],
            "place": [{"id": "site-a", "role": "install"}],
            "productCharacteristic": [
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"}
            ],
        }
    )
    assert parsed.action == "activate"
    assert parsed.order_item_id == "1"
    assert parsed.site_id == "site-a"
    assert parsed.order_id == "order-1"


def test_parse_product_termination() -> None:
    parsed = domain.parse_product_body(
        {"status": "terminated", "productOrderItem": [{"id": "1"}]}
    )
    assert parsed.action == "terminate"


def test_parse_service_body() -> None:
    parsed = domain.parse_service_body(
        {
            "@type": "Service",
            "state": "active",
            "serviceOrderItem": [{"id": "2"}],
            "place": [{"id": "site-b", "role": "install"}],
        }
    )
    assert parsed.action == "activate"
    assert parsed.order_item_id == "2"
    assert parsed.site_id == "site-b"


def test_parse_resource_body() -> None:
    parsed = domain.parse_resource_body(
        {
            "@type": "Resource",
            "usageState": "active",
            "administrativeState": "unlocked",
            "resourceCharacteristic": [
                {"name": "galaxyOrderItemRef", "valueType": "string", "value": "3"},
                {"name": "galaxyOrderId", "valueType": "string", "value": "order-1"},
            ],
            "place": {"id": "site-c", "role": "install"},
        }
    )
    assert parsed.action == "activate"
    assert parsed.order_item_id == "3"
    assert parsed.site_id == "site-c"
    assert parsed.order_id == "order-1"


def test_parse_resource_termination() -> None:
    parsed = domain.parse_resource_body(
        {
            "usageState": "idle",
            "administrativeState": "shutdown",
            "resourceCharacteristic": [
                {"name": "galaxyOrderItemRef", "valueType": "string", "value": "3"}
            ],
        }
    )
    assert parsed.action == "terminate"


def test_parse_rejects_missing_order_item_reference() -> None:
    import pytest

    with pytest.raises(ValueError):
        domain.parse_product_body({"status": "active"})
    with pytest.raises(ValueError):
        domain.parse_resource_body({"usageState": "active"})


def test_scenario_catalogue() -> None:
    catalogue = domain.scenario_catalogue()
    assert [info.name for info in catalogue] == [
        "happy-path",
        "reject",
        "timeout",
        "late-confirm",
    ]
    assert all(info.description for info in catalogue)
