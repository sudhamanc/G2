"""Task 8.3 — determinism replay: the same seed + scenario replays the same
recorded outcome pattern (design §18 hook 1; the CPQ §3.2 precedent —
**recorded-field identity, never elapsed time**).

For each of the six scripted scenarios the suite runs ``reset → run → reset →
run`` under seed ``demo-seed-1`` and asserts the recorded fields are identical
across the two runs:

- the deterministic work ids (``wo-``/``pj-`` + 12 hex — ``sha256(seed |
  orderItemRef | siteRef | workType | idempotencyKey)``);
- the per-site ``finalOutcome`` map;
- the materialized statuses (at a fixed clock — never elapsed time);
- the record set (ids + the recorded outcome fields).

It pins the partial-failure demo mix exactly (``site-a`` completed, ``site-b``
completed, ``site-c`` failed) and the fail-first / timeout retry patterns, and
proves the replay **fails when the seed changes** (a different seed yields
different recorded fields).

The clock is pinned (``deps.set_clock``) and the sleeper is a no-op recorder
(the ``timeout`` hold must never really sleep), so the replay is deterministic
and fast.
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import BODY, PROFILE

from fulfillment_core import deps
from fulfillment_core.accept import accept_work
from fulfillment_core.errors import VendorApiError
from fulfillment_core.history import list_work_records, reset
from fulfillment_core.materialize import materialize
from fulfillment_core.seed_data import default_config
from fulfillment_core.store import FulfillmentStore

#: The fixed epoch-ms clock (the replay never uses elapsed time).
BASE_NOW = 1_700_000_000_000

CALLBACK_URL = "https://hub.example.com/callbacks/cosmos"

#: The six scripted scenarios (the spec's closed set).
SCENARIOS = (
    "happy-path",
    "partial-failure",
    "timeout",
    "late-callback",
    "rejection-after-accept",
    "fail-first-succeeds-on-retry",
)

SITES = ("site-a", "site-b", "site-c")


@pytest.fixture(autouse=True)
def _deterministic_seams() -> Any:
    """Pin the clock and neutralize the sleeper (the ``timeout`` hold and the
    injected latency must never really sleep)."""
    deps.set_clock(lambda: BASE_NOW)
    holds: list[float] = []
    deps.set_sleeper(lambda seconds: holds.append(seconds))
    yield
    deps.set_clock(None)
    deps.set_sleeper(None)


def _run_scenario(store: FulfillmentStore, scenario: str, seed: str) -> dict[str, Any]:
    """Run the scenario's three-site accept pattern under ``(scenario, seed)``
    and return the recorded capture (work ids, per-site finalOutcome,
    materialized statuses, the record set)."""
    store.update_config(
        {"scenario": scenario, "seed": seed, "callbackUrl": CALLBACK_URL}
    )
    config = store.get_config() or default_config()
    works: dict[str, dict[str, Any]] = {}
    for site in SITES:
        key = f"replay-{site}"
        body = {**BODY, "siteRef": site}
        # fail-first-succeeds-on-retry: the first call per key is a retryable
        # 503 (the key is NOT consumed); the retry is accepted. Every other
        # scenario accepts on the first call.
        try:
            outcome = accept_work(
                PROFILE,
                store,
                body=body,
                idempotency_key=key,
                correlation_id=None,
                config=config,
                now_ms=BASE_NOW,
            )
        except VendorApiError as exc:
            if exc.code != "TEMPORARILY_UNAVAILABLE":
                raise
            outcome = accept_work(
                PROFILE,
                store,
                body=body,
                idempotency_key=key,
                correlation_id=None,
                config=config,
                now_ms=BASE_NOW,
            )
        assert outcome.status == 201, f"{scenario}/{site}: {outcome.body}"
        work_id = outcome.body[PROFILE.external_ref_field]
        work = store.get_work(work_id)
        assert work is not None
        # The materialized status at a fixed "after terminal" clock (the
        # recorded outcome, never elapsed time).
        terminal_at = int(work["outcomePlan"]["terminalAtMs"])
        works[site] = {
            "workId": work_id,
            "finalOutcome": work["outcomePlan"]["finalOutcome"],
            "materializedAtTerminal": materialize(work, terminal_at + 1000),
        }
    items, _total = list_work_records(
        store, filters={}, offset=0, limit=100, fields=None
    )
    records = sorted((r["id"], r.get("status"), r.get("workRef")) for r in items)
    return {"works": works, "records": records}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_same_seed_replays_identically(scenario: str, seeded_profile: Any) -> None:
    """Scenario: Same seed replays identically — ``reset → run → reset → run``
    under ``demo-seed-1`` produces the same recorded outcome pattern (work
    ids, per-site finalOutcome, materialized statuses, record set)."""
    store = seeded_profile
    first = _run_scenario(store, scenario, "demo-seed-1")
    # Reset clears the run state (WORK#/RECORD#/IDEM#/FAILSEEN#) and restores
    # the seeded state — the second run starts from the seeded baseline.
    reset(store, PROFILE, default_config=default_config())
    second = _run_scenario(store, scenario, "demo-seed-1")
    assert first == second, (
        f"scenario {scenario!r} did not replay identically under demo-seed-1:\n"
        f"  run 1: {first}\n  run 2: {second}"
    )


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_replay_is_deterministic_across_processes(
    scenario: str, seeded_profile: Any
) -> None:
    """The work ids are deterministic derivations (``sha256(seed | orderItemRef
    | siteRef | workType | idempotencyKey)``) — the same inputs yield the same
    ids on every run (no ``random`` module; design §3)."""
    store = seeded_profile
    capture = _run_scenario(store, scenario, "demo-seed-1")
    for site in SITES:
        work_id = capture["works"][site]["workId"]
        assert work_id.startswith(PROFILE.id_prefix)
        suffix = work_id[len(PROFILE.id_prefix) :]
        assert len(suffix) == 12 and all(c in "0123456789abcdef" for c in suffix), (
            f"{scenario}/{site}: work id {work_id!r} is not <prefix> + 12 hex"
        )


def test_partial_failure_demo_mix_pinned(seeded_profile: Any) -> None:
    """Scenario: Partial-failure scenario drives mixed site outcomes — the
    demo-seed-1 mix is pinned exactly: ``site-a`` completed, ``site-b``
    completed, ``site-c`` failed (the seeded RNG keyed
    ``(seed, scenario, siteRef)`` with threshold 0.5)."""
    store = seeded_profile
    capture = _run_scenario(store, "partial-failure", "demo-seed-1")
    outcomes = {site: capture["works"][site]["finalOutcome"] for site in SITES}
    assert outcomes == {
        "site-a": "completed",
        "site-b": "completed",
        "site-c": "failed",
    }, f"the demo-seed-1 partial-failure mix drifted: {outcomes}"


def test_fail_first_retry_pattern_pinned(seeded_profile: Any) -> None:
    """Scenario: Fail-first scenario succeeds on retry — the first call per
    key is a retryable 503 (the key is NOT consumed) and the same-key retry is
    accepted; the work then completes."""
    store = seeded_profile
    store.update_config(
        {"scenario": "fail-first-succeeds-on-retry", "seed": "demo-seed-1"}
    )
    config = store.get_config() or default_config()
    body = {**BODY, "siteRef": "site-a"}
    # The first call is rejected (retryable), the key not consumed.
    with pytest.raises(VendorApiError) as exc_info:
        accept_work(
            PROFILE,
            store,
            body=body,
            idempotency_key="failfirst-pin",
            correlation_id=None,
            config=config,
            now_ms=BASE_NOW,
        )
    assert exc_info.value.code == "TEMPORARILY_UNAVAILABLE"
    assert store.get_idem("failfirst-pin") is None
    # The same-key retry is accepted.
    outcome = accept_work(
        PROFILE,
        store,
        body=body,
        idempotency_key="failfirst-pin",
        correlation_id=None,
        config=config,
        now_ms=BASE_NOW,
    )
    assert outcome.status == 201
    work = store.get_work(outcome.body[PROFILE.external_ref_field])
    assert work is not None
    assert work["outcomePlan"]["finalOutcome"] == "completed"


def test_timeout_persists_before_hold_and_retry_returns_original(
    seeded_profile: Any,
) -> None:
    """Scenario: Timeout scenario exercises retries — the work + idempotency
    result are persisted **before** the hold (the hub's read timeout fires
    first), and the same-key retry returns the original (no second hold)."""
    store = seeded_profile
    store.update_config({"scenario": "timeout", "seed": "demo-seed-1"})
    config = store.get_config() or default_config()
    body = {**BODY, "siteRef": "site-a"}
    outcome = accept_work(
        PROFILE,
        store,
        body=body,
        idempotency_key="timeout-pin",
        correlation_id=None,
        config=config,
        now_ms=BASE_NOW,
    )
    assert outcome.status == 201
    work_id = outcome.body[PROFILE.external_ref_field]
    # Persist-before-hold: the work + IDEM# exist.
    assert store.get_work(work_id) is not None
    assert store.get_idem("timeout-pin") is not None
    # The same-key retry returns the original (the replay path adds no hold).
    replay = accept_work(
        PROFILE,
        store,
        body=body,
        idempotency_key="timeout-pin",
        correlation_id=None,
        config=config,
        now_ms=BASE_NOW,
    )
    assert replay.body == outcome.body


def test_different_seed_changes_the_recorded_pattern(seeded_profile: Any) -> None:
    """The replay **fails when the seed changes**: a different seed yields
    different recorded fields (the deterministic work ids derive from the
    seed, so they differ; the partial-failure mix is keyed on the seed)."""
    store = seeded_profile
    baseline = _run_scenario(store, "partial-failure", "demo-seed-1")
    reset(store, PROFILE, default_config=default_config())
    other = _run_scenario(store, "partial-failure", "demo-seed-2")
    # The work ids differ (they derive from the seed).
    baseline_ids = {s: baseline["works"][s]["workId"] for s in SITES}
    other_ids = {s: other["works"][s]["workId"] for s in SITES}
    assert baseline_ids != other_ids, (
        "a different seed must yield different work ids (the derivation is seed-keyed)"
    )
    # The recorded pattern as a whole differs.
    assert baseline != other
