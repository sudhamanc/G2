"""The simulator's domain logic (design §9.1–§9.3 — task 7.1): the five
scripted scenarios, the seeded-RNG derivation and the deterministic charge-id
derivation.

Pure module — no I/O.

**Seeded-RNG derivation for identical replay.** A seeded RNG derived from
``(seed, scenario, charge_counter, attempt)`` (the CPQ/inventory-simulator
precedent's derivation) decides injected latencies and failure injection, so
the same seed plus the same scenario replays the same outcome pattern (the
spec's scenario).

**The charge id is deterministic** — ``ch-<sha256(seed|orderItemRef|kind)[:12]>``
— so polling resolves it and replays are identical.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "SCENARIOS",
    "ScenarioInfo",
    "derive_rng",
    "deterministic_charge_id",
    "resolve_injection",
    "scenario_catalogue",
]

#: The five scripted scenarios (the contract's ``Scenario`` enum).
SCENARIOS: tuple[str, ...] = (
    "happy",
    "slow",
    "reject-charge-start",
    "late-confirmation",
    "down",
)

#: One-line descriptions (the contract's scenario catalogue).
SCENARIO_DESCRIPTIONS: dict[str, str] = {
    "happy": "Accepts charge starts; confirms via the signed callback after callbackDelayMs.",
    "slow": "Injects high response latency; charge starts still succeed (a same-key retry returns the original).",
    "reject-charge-start": "Rejects every charge start with a vendor-style error; no charge is created.",
    "late-confirmation": "Accepts the charge but confirms only after a delay longer than the platform's callback timeout (polling fallback).",
    "down": "Rejects every data call with a vendor-style error; no state changes.",
}

#: The charge kinds (the contract's ``ChargeRecordKind``).
ChargeKind = Literal["charge-start", "charge-stop"]


@dataclass(frozen=True)
class ScenarioInfo:
    """One scenario catalogue entry (contract › scenarios list)."""

    name: str
    description: str


def scenario_catalogue() -> list[ScenarioInfo]:
    return [ScenarioInfo(name, SCENARIO_DESCRIPTIONS[name]) for name in SCENARIOS]


# --------------------------------------------------------------------------
# Seeded-RNG derivation (design §9.3 — the CPQ precedent's derivation)
# --------------------------------------------------------------------------


def derive_rng(
    seed: str, scenario: str, charge_counter: int, attempt: int
) -> random.Random:
    """The seeded RNG for one attempt: ``random.Random("<seed>|<scenario>|
    <counter>|<attempt>")`` — the same inputs always produce the same
    sequence, so the same seed plus the same scenario replays the same
    outcome pattern."""
    return random.Random(f"{seed}|{scenario}|{charge_counter}|{attempt}")


@dataclass(frozen=True)
class Injection:
    """One attempt's deterministic injection under the seeded RNG."""

    latency_ms: int
    fails: bool


def resolve_injection(
    rng: random.Random, *, latency_ms: int, failure_rate: float
) -> Injection:
    """The injected latency (jittered around the configured base) and whether
    this attempt fails (the configured failure rate — percent, RNG-decided)."""
    # The latency jitter is ±25% of the base (deterministic per seed).
    jitter = 0.75 + rng.random() * 0.5
    latency = int(latency_ms * jitter) if latency_ms > 0 else 0
    # failureRate is a percent (contract › SimulatorConfig: 0–100).
    fails = failure_rate > 0 and rng.random() * 100.0 < failure_rate
    return Injection(latency_ms=latency, fails=fails)


# --------------------------------------------------------------------------
# Deterministic charge-id derivation (design §9.3)
# --------------------------------------------------------------------------


def deterministic_charge_id(*, seed: str, order_item_ref: str, kind: str) -> str:
    """``ch-<sha256(seed|orderItemRef|kind)[:12]>`` — deterministic per seed +
    order-item reference + kind, so polling resolves it and replays are
    identical."""
    digest = hashlib.sha256(f"{seed}|{order_item_ref}|{kind}".encode()).hexdigest()
    return f"ch-{digest[:12]}"
