"""The six scenario scripts and the gate rules (design §3 — task 3.3).

The scenario names are pinned by the spec; the scripts' deterministic rules
live here as **pure functions** (the accept pipeline in ``accept.py`` wires
them to the store):

1. ``happy-path`` — fixed seeded step durations, no jitter;
2. ``partial-failure`` — ``frac(seed, scenario, "partial", siteRef) <
   partialFailureThreshold`` (0.5) ⇒ the site's work fails; the key is
   **site-keyed, not arrival-ordered**;
3. ``timeout`` — the transaction runs **first**, then the response holds
   ``timeoutHoldMs`` (no hold on the ``IDEM#`` replay path);
4. ``late-callback`` — the happy-path plan; the operator-configured
   unbounded ``callbackDelayMs``; the fast lane only when
   ``0 < due - now <= 900 s``;
5. ``rejection-after-accept`` — every accepted work fails in flight;
6. ``fail-first-succeeds-on-retry`` — the ``FAILSEEN#`` rule: first sighting
   503 ``TEMPORARILY_UNAVAILABLE``, key **not** consumed, retry accepted.

The ``failureRate`` overlay keys on the **call counter** (never poisons the
idempotency key; never alters ``rejection-after-accept``'s in-flight
failure; does not fire inside the timeout hold; config override wins over
scenario defaults).
"""

from __future__ import annotations

from fulfillment_core.plan import (
    SCENARIO_FAIL_FIRST,
    SCENARIO_HAPPY_PATH,
    SCENARIO_LATE_CALLBACK,
    SCENARIO_NAMES,
    SCENARIO_PARTIAL_FAILURE,
    SCENARIO_REJECTION_AFTER_ACCEPT,
    SCENARIO_TIMEOUT,
)
from fulfillment_core.rng import frac

__all__ = [
    "SCENARIO_CATALOG",
    "SCENARIO_NAMES",
    "fail_first_decision",
    "failure_rate_hit",
    "partial_failure_site",
]

#: The scenario catalog served by ``GET /_sim/<sys>/scenarios`` (the seeded
#: ``SCENARIO#`` items carry the same descriptions + parameters).
SCENARIO_CATALOG: tuple[dict[str, str], ...] = (
    {
        "name": SCENARIO_HAPPY_PATH,
        "description": "Accepts work; completes via the plausible progression; signs and delivers the completion callback after callbackDelayMs.",
    },
    {
        "name": SCENARIO_PARTIAL_FAILURE,
        "description": "Per-site outcome from the seeded RNG keyed (seed, scenario, siteRef) — a deterministic mix of completed and failed sites on replay.",
    },
    {
        "name": SCENARIO_TIMEOUT,
        "description": "Persists the work, then holds the response timeoutHoldMs — the caller's read timeout fires first; the same-key retry returns the original work.",
    },
    {
        "name": SCENARIO_LATE_CALLBACK,
        "description": "Completes on schedule but delivers the callback after a configured delay longer than the platform's callback timeout — exercises the polling fallback.",
    },
    {
        "name": SCENARIO_REJECTION_AFTER_ACCEPT,
        "description": "Accepts the work, then fails it in flight at planned times with a vendor error and a signed failure callback — the deliberate failure Act 3 recovers from with saga compensation.",
    },
    {
        "name": SCENARIO_FAIL_FIRST,
        "description": "Fails the first call for an idempotency key with a retryable vendor error; the same-key retry is accepted and the work completes.",
    },
)

#: The seeded scenario parameters (design §7 — the ``SCENARIO#`` items).
SCENARIO_PARAMETERS: dict[str, dict[str, object]] = {
    SCENARIO_HAPPY_PATH: {"description": SCENARIO_CATALOG[0]["description"]},
    SCENARIO_PARTIAL_FAILURE: {
        "description": SCENARIO_CATALOG[1]["description"],
        "partialFailureThreshold": 0.5,
    },
    SCENARIO_REJECTION_AFTER_ACCEPT: {
        "description": SCENARIO_CATALOG[4]["description"],
        "failAfterOffsetMs": 2000,
    },
    SCENARIO_TIMEOUT: {
        "description": SCENARIO_CATALOG[2]["description"],
        "defaultTimeoutHoldMs": 20000,
        "maxTimeoutHoldMs": 25000,
    },
    SCENARIO_LATE_CALLBACK: {"description": SCENARIO_CATALOG[3]["description"]},
    SCENARIO_FAIL_FIRST: {"description": SCENARIO_CATALOG[5]["description"]},
}


def partial_failure_site(seed: str, site_ref: str, threshold: float) -> bool:
    """True when the site's work fails under ``partial-failure``.

    ``frac(seed, scenario, "partial", siteRef) < threshold`` — stable per
    site, independent of arrival order (design §3). Pinned demo expectation
    (seed ``demo-seed-1``, threshold 0.5): ``site-a`` 0.9856 ⇒ completed,
    ``site-b`` 0.8288 ⇒ completed, ``site-c`` 0.0371 ⇒ **failed**.
    """
    return frac(seed, SCENARIO_PARTIAL_FAILURE, "partial", site_ref) < threshold


def failure_rate_hit(
    seed: str, scenario: str, call_counter: int, failure_rate: float
) -> bool:
    """True when the ``failureRate`` overlay rejects this call.

    ``frac(seed, scenario, "failrate", callCounter) * 100 < failureRate`` —
    keyed on the **call counter**, so a rejected call never poisons its
    idempotency key (the platform's same-key retry re-draws at the next
    counter value and proceeds). Pinned example (seed ``demo-seed-1``,
    scenario ``partial-failure``, rate 50): counters 1–6 ⇒ reject, pass,
    reject, pass, pass, reject (43.58 / 53.40 / 16.22 / 57.09 / 60.00 /
    11.07).
    """
    if failure_rate <= 0:
        return False
    return frac(seed, scenario, "failrate", call_counter) * 100 < failure_rate


def fail_first_decision(*, idem_hit: bool, failseen_hit: bool) -> str:
    """The ``fail-first-succeeds-on-retry`` gate decision (design §3).

    - ``idem_hit`` → ``"replay"`` — the original result (no gate, no hold);
    - first sighting (no ``IDEM#``, no ``FAILSEEN#``) → ``"reject-first"``
      — put ``FAILSEEN#`` and answer 503; the key is **not** consumed;
    - the same-key retry sees the sighting → ``"proceed"`` — accepted.
    """
    if idem_hit:
        return "replay"
    if not failseen_hit:
        return "reject-first"
    return "proceed"
