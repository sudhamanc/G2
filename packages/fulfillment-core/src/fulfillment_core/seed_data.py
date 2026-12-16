"""The shared seeded defaults (design §7 — task 6.1).

The default configuration is **identical for both simulators** (the vendor
voice differs in the profile, not the defaults): ``happy-path``,
``demo-seed-1``, ``latencyMs`` 0, ``failureRate`` 0, ``callbackDelayMs``
500, ``callbackUrl`` **null — the fail-safe default** (callbacks are not
delivered until an operator points them; the CPQ ``targetUrl`` precedent),
``timeoutHoldMs`` 20000, counters 0. The per-simulator work-type catalogs
live in each shell's ``profile.py``; the scenario parameters in
:mod:`fulfillment_core.scenario`.
"""

from __future__ import annotations

from typing import Any

__all__ = ["default_config"]


def default_config() -> dict[str, Any]:
    """The seeded default config (reset restores it — except ``callbackUrl``,
    which a reset preserves; only an explicit ``PUT {"callbackUrl": null}``
    clears it)."""
    return {
        "scenario": "happy-path",
        "seed": "demo-seed-1",
        "latencyMs": 0,
        "failureRate": 0,
        "callbackDelayMs": 500,
        "callbackUrl": None,
        "timeoutHoldMs": 20000,
        "workCounter": 0,
        "callCounter": 0,
    }
