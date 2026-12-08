"""The seeded demo data (design §9.1, §9.3 — task 7.1).

The simulator is seeded with its demo billing accounts (``ba-77``, ``ba-88``)
and the deterministic default configuration. ``POST /_sim/nrm/seed`` is
idempotent; ``POST /_sim/nrm/reset`` clears the run state and restores this
seeded state.
"""

from __future__ import annotations

from typing import Any

__all__ = ["DEFAULT_CONFIG", "seeded_accounts"]

#: The seeded default config (design §9.2 — reset restores it). The per-
#: scenario latency/callback-delay defaults are applied when the scenario is
#: switched (the router's ``put_config``), so the stored defaults are the
#: ``happy`` baseline.
DEFAULT_CONFIG: dict[str, Any] = {
    "scenario": "happy",
    "seed": "demo-seed-1",
    "latencyMs": 250,
    "failureRate": 0.0,
    "callbackDelayMs": 500,
    "callbackUrl": None,
}

#: The per-scenario effective defaults applied when the scenario is switched
#: without an explicit latency/callback-delay in the same request (design
#: §9.2 — ``slow`` injects latency beyond the hub's 15 s read timeout;
#: ``late-confirmation`` delays the confirmation beyond the platform's
#: confirmation deadline).
#:
#: CR-SIM-02: the late-confirmation delay (180 s) must stay BELOW the
#: simulator function's timeout (300 s — infra/lib/nrm-simulator-stack.ts).
#: The callback sleep happens INSIDE the invocation, so a delay at/above the
#: timeout kills the invocation before the signed callback fires — the old
#: 300000 ms default never delivered its callback. 180 s still exceeds the
#: platform's 120 s confirmation deadline, so the polling fallback retrieves
#: the confirmation first and the late callback then races it (the scenario's
#: point: demonstrate the poll-then-late-callback race).
SCENARIO_DEFAULTS: dict[str, dict[str, int]] = {
    "happy": {"latencyMs": 250, "callbackDelayMs": 500},
    "slow": {"latencyMs": 16000, "callbackDelayMs": 500},
    "reject-charge-start": {"latencyMs": 250, "callbackDelayMs": 500},
    "late-confirmation": {"latencyMs": 250, "callbackDelayMs": 180000},
    "down": {"latencyMs": 250, "callbackDelayMs": 500},
}


#: The seeded demo billing accounts (the platform references them as ``ba-77``
#: / ``ba-88``).
def seeded_accounts() -> list[dict[str, Any]]:
    return [
        {
            "id": "ba-77",
            "name": "Acme Corp — primary billing account",
            "currency": "USD",
            "status": "active",
        },
        {
            "id": "ba-88",
            "name": "Acme Corp — secondary billing account",
            "currency": "USD",
            "status": "active",
        },
    ]
