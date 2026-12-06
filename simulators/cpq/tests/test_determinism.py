"""Determinism tests (task 7.3, design §3.2 / §10).

Spec scenarios: "Same seed replays identically" and "Seeded replay is
deterministic". The seeded-RNG derivation
``random.Random(f"{seed}|{scenario}|{counter}|{attempt}")`` makes the recorded
outcome pattern — the per-attempt log (``outcome``, ``responseStatus``,
``plannedLatencyMs``, ``injected``), the final ``status`` and ``attempts`` — a
**pure function** of ``(seed, scenario, counter, attempt, failureRate,
latencyMs)``. No wall-clock or unseeded randomness lives outside that path.

The assertion is on the **recorded fields**, never wall-clock elapsed time (the
sleep is the feature; the recorded plan is the deterministic part).

Run: ``uv run pytest simulators/cpq/tests/test_determinism.py -q``
"""

from __future__ import annotations

import uuid
from typing import Any

PUBLIC_TARGET = "https://abc123.execute-api.us-east-2.amazonaws.com"

#: Recorded fields that constitute the deterministic outcome pattern. Timestamps
#: (``startedAt``, ``createdAt``, ``updatedAt``), the submission ``id`` (a uuid4)
#: and the correlation id are **excluded** — they are wall-clock / random and
#: outside the seeded path by design.
_PATTERN_FIELDS = (
    "attempt",
    "outcome",
    "responseStatus",
    "plannedLatencyMs",
    "injected",
)


def _pattern(record: dict[str, Any]) -> dict[str, Any]:
    """The deterministic outcome pattern of a submission record."""
    return {
        "status": record["status"],
        "attempts": record["attempts"],
        "attemptLog": [
            {field: entry.get(field) for field in _PATTERN_FIELDS}
            for entry in record["attemptLog"]
        ],
    }


def _run_once(
    client: Any,
    *,
    scenario: str,
    seed: str,
    failure_rate: float | None,
) -> dict[str, Any]:
    """Reset → configure → submit once; return the submission record.

    ``POST /reset`` clears the history and restores the seeded config
    (``submissionCounter`` back to 0), so every run starts from the same state
    and the first submission uses counter 1 — the seeded-RNG derivation is
    therefore identical across runs for the same seed.
    """
    status, _payload, _headers = client.call("POST", "/reset", {})
    assert status == 200
    config: dict[str, Any] = {
        "targetUrl": PUBLIC_TARGET,
        "seed": seed,
        "scenario": scenario,
    }
    if failure_rate is not None:
        config["failureRate"] = failure_rate
    status, _payload, _headers = client.call("PUT", "/config", config)
    assert status == 200
    status, record, _headers = client.call(
        "POST", "/submissions", {}, headers={"Idempotency-Key": f"det-{uuid.uuid4()}"}
    )
    assert status == 201, record
    return record


def test_same_seed_replays_identically__downstream_error(api: Any) -> None:
    """Spec: "Same seed replays identically" — ``downstream-error``.

    Two runs under the **same** seed and scenario record the **same** outcome
    pattern: the same attempts fail (injected), the same latencies apply, the
    same final state. The seed ``det-B`` under a 50% failure rate produces a
    multi-attempt pattern (fail, fail, success), so the comparison is
    meaningful — not a single trivially-successful attempt.
    """
    client = api[0]
    first = _run_once(
        client, scenario="downstream-error", seed="det-B", failure_rate=50.0
    )
    second = _run_once(
        client, scenario="downstream-error", seed="det-B", failure_rate=50.0
    )
    # The pattern is non-trivial: more than one attempt was made.
    assert first["attempts"] > 1, "the chosen seed should exercise retries"
    assert _pattern(first) == _pattern(second), (
        "the same seed must replay the identical recorded outcome pattern"
    )


def test_same_seed_replays_identically__happy(api: Any) -> None:
    """Spec: "Same seed replays identically" — ``happy``.

    The happy scenario (0% failure, 0 latency) records a single successful
    attempt; two runs under the same seed are identical.
    """
    client = api[0]
    first = _run_once(client, scenario="happy", seed="det-happy", failure_rate=0.0)
    second = _run_once(client, scenario="happy", seed="det-happy", failure_rate=0.0)
    assert first["status"] == "completed"
    assert first["attempts"] == 1
    assert _pattern(first) == _pattern(second)


def test_seed_change_changes_the_recorded_pattern__downstream_error(api: Any) -> None:
    """The recorded pattern is a function of the seed — it changes when the seed does.

    This is the flip side of "same seed replays identically": under a 50%
    failure rate, seed ``det-A`` succeeds on the first attempt while seed
    ``det-B`` fails twice before succeeding on the third. The two recorded
    patterns differ, proving the outcome is seeded (and that a wall-clock leak
    would not masquerade as determinism).
    """
    client = api[0]
    a = _run_once(client, scenario="downstream-error", seed="det-A", failure_rate=50.0)
    b = _run_once(client, scenario="downstream-error", seed="det-B", failure_rate=50.0)
    assert _pattern(a) != _pattern(b), (
        "different seeds must produce different recorded outcome patterns"
    )
