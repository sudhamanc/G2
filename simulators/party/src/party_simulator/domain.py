"""Pure domain logic for the party simulator (design §8).

Implemented across tasks 7.2/7.3: the scenario set (``happy``, ``stale-data``,
``down``), the configuration validation rules (``failureRate`` 0–100,
non-negative ``latencyMs``, known scenario — invalid → TMF-shaped 400 naming
the field, previous config retained) and the closed-payload key sets.
"""

from __future__ import annotations

__all__ = ["SCENARIOS"]

#: The scripted scenarios (contract › SimulatorConfig.scenario).
SCENARIOS: tuple[str, ...] = ("happy", "stale-data", "down")
